//+------------------------------------------------------------------+
//|                                            ClaudeTradeBridge.mq5 |
//| Hands every closed trade to the local Python bridge and shows    |
//| the review it sends back on a small panel on the chart.          |
//|                                                                  |
//| MT5 never waits on Python: OnTradeTransaction writes one small   |
//| JSON file to the terminal's shared Files folder and returns. The |
//| bridge answers with a file the timer picks up. If the bridge is  |
//| down, trades queue in the inbox and are reviewed when it starts. |
//+------------------------------------------------------------------+
#property copyright "github.com/vladimir120307-droid"
#property link      "https://github.com/vladimir120307-droid/mt5-claude-bridge"
#property version   "1.00"
#property description "Closed trades to the Claude review bridge, reviews back on a chart panel."

#include <Controls\Dialog.mqh>
#include <Controls\Label.mqh>

input string InpFolder = "TradeBridge"; // Folder under Terminal\Common\Files
input int    InpPollMs = 250;           // How often the panel checks for reviews, ms
input long   InpMagic  = -1;            // -1: every trade; otherwise only this magic number

#define PANEL_LINES 6
#define WRAP_CHARS  62

//+------------------------------------------------------------------+
//| The panel: six lines of text in a standard dialog                |
//+------------------------------------------------------------------+
class CBridgePanel : public CAppDialog
  {
private:
   CLabel            m_line[PANEL_LINES];
public:
   virtual bool      Create(const long chart,const string name,const int subwin,
                            const int x1,const int y1,const int x2,const int y2);
   void              Line(const int i,const string text,const color clr);
  };

bool CBridgePanel::Create(const long chart,const string name,const int subwin,
                          const int x1,const int y1,const int x2,const int y2)
  {
   if(!CAppDialog::Create(chart,name,subwin,x1,y1,x2,y2))
      return(false);
   for(int i=0; i<PANEL_LINES; i++)
     {
      //--- coordinates are inside the client area; Add() moves them into place
      if(!m_line[i].Create(chart,name+"_line"+IntegerToString(i),subwin,8,4+i*19,ClientAreaWidth()-8,21+i*19))
         return(false);
      m_line[i].FontSize(9);
      if(!Add(m_line[i]))
         return(false);
     }
   return(true);
  }

void CBridgePanel::Line(const int i,const string text,const color clr)
  {
   if(i<0 || i>=PANEL_LINES)
      return;
   m_line[i].Text(text);
   m_line[i].Color(clr);
  }

CBridgePanel ExtPanel;
ulong        g_last_status_ms=0;

//+------------------------------------------------------------------+
//| JSON helpers                                                     |
//+------------------------------------------------------------------+
string JsonEscape(const string text)
  {
   string s=text;
   StringReplace(s,"\\","\\\\");
   StringReplace(s,"\"","\\\"");
   StringReplace(s,"\r"," ");
   StringReplace(s,"\n"," ");
   StringReplace(s,"\t"," ");
   return(s);
  }

string JStr(const string key,const string value,const bool last=false)
  {
   return("\""+key+"\":\""+JsonEscape(value)+"\""+(last ? "" : ","));
  }

string JNum(const string key,const double value,const int digits,const bool last=false)
  {
   return("\""+key+"\":"+DoubleToString(value,digits)+(last ? "" : ","));
  }

string JInt(const string key,const long value,const bool last=false)
  {
   return("\""+key+"\":"+IntegerToString(value)+(last ? "" : ","));
  }

//--- the value of "key" in a flat JSON object written by the bridge (strings, numbers, words)
string JsonGet(const string json,const string key)
  {
   string pattern="\""+key+"\":";
   int p=StringFind(json,pattern);
   if(p<0)
      return("");
   p+=StringLen(pattern);
   int n=StringLen(json);
   while(p<n && StringGetCharacter(json,p)==' ')
      p++;
   if(p>=n)
      return("");
   if(StringGetCharacter(json,p)!='"')
     {
      int e=p;
      while(e<n)
        {
         ushort c=StringGetCharacter(json,e);
         if(c==',' || c=='}')
            break;
         e++;
        }
      return(StringSubstr(json,p,e-p));
     }
   string out="";
   for(p++; p<n; p++)
     {
      ushort c=StringGetCharacter(json,p);
      if(c=='\\' && p+1<n)
        {
         p++;
         ushort e=StringGetCharacter(json,p);
         out+=(e=='n' || e=='t' || e=='r') ? " " : ShortToString(e);
         continue;
        }
      if(c=='"')
         break;
      out+=ShortToString(c);
     }
   return(out);
  }

//+------------------------------------------------------------------+
//| What closed the deal, as a word                                  |
//+------------------------------------------------------------------+
string ReasonText(const long reason)
  {
   switch((int)reason)
     {
      case DEAL_REASON_CLIENT:  return("client");
      case DEAL_REASON_MOBILE:  return("mobile");
      case DEAL_REASON_WEB:     return("web");
      case DEAL_REASON_EXPERT:  return("expert");
      case DEAL_REASON_SL:      return("sl");
      case DEAL_REASON_TP:      return("tp");
      case DEAL_REASON_SO:      return("so");
      case DEAL_REASON_ROLLOVER:return("rollover");
      case DEAL_REASON_VMARGIN: return("vmargin");
      case DEAL_REASON_SPLIT:   return("split");
     }
   return("other");
  }

//+------------------------------------------------------------------+
//| The closed trade as one line of JSON                             |
//+------------------------------------------------------------------+
string ClosedTradeJson(const ulong deal)
  {
//--- read the closing deal first: HistorySelectByPosition below replaces the selection
   string symbol  =HistoryDealGetString(deal,DEAL_SYMBOL);
   long   pos_id  =HistoryDealGetInteger(deal,DEAL_POSITION_ID);
   long   type    =HistoryDealGetInteger(deal,DEAL_TYPE);
   double volume  =HistoryDealGetDouble(deal,DEAL_VOLUME);
   double price   =HistoryDealGetDouble(deal,DEAL_PRICE);
   double profit  =HistoryDealGetDouble(deal,DEAL_PROFIT);
   double comm    =HistoryDealGetDouble(deal,DEAL_COMMISSION);
   double swp     =HistoryDealGetDouble(deal,DEAL_SWAP);
   double sl      =HistoryDealGetDouble(deal,DEAL_SL);
   double tp      =HistoryDealGetDouble(deal,DEAL_TP);
   long   magic   =HistoryDealGetInteger(deal,DEAL_MAGIC);
   long   close_ms=HistoryDealGetInteger(deal,DEAL_TIME_MSC);
   long   reason  =HistoryDealGetInteger(deal,DEAL_REASON);
   string comment =HistoryDealGetString(deal,DEAL_COMMENT);
//--- the opening deal of the same position: entry price, time, commission and the stop it opened with.
//--- DEAL_SL of the closing deal is the stop at the moment of closing, which a trailing stop has moved,
//--- so R is measured against the opening stop and the closing one is sent alongside it.
   double open_price=0.0, open_comm=0.0, open_sl=0.0, open_tp=0.0;
   long   open_ms=close_ms;
   if(HistorySelectByPosition(pos_id))
     {
      int total=HistoryDealsTotal();
      for(int i=0; i<total; i++)
        {
         ulong d=HistoryDealGetTicket(i);
         if(d>0 && HistoryDealGetInteger(d,DEAL_ENTRY)==DEAL_ENTRY_IN)
           {
            open_price=HistoryDealGetDouble(d,DEAL_PRICE);
            open_ms   =HistoryDealGetInteger(d,DEAL_TIME_MSC);
            open_comm =HistoryDealGetDouble(d,DEAL_COMMISSION);
            open_sl   =HistoryDealGetDouble(d,DEAL_SL);
            open_tp   =HistoryDealGetDouble(d,DEAL_TP);
            break;
           }
        }
     }
   if(open_price==0.0)
     {
      PrintFormat("Bridge: no opening deal found for position %I64d, deal %I64u skipped",pos_id,deal);
      return("");
     }
   int digits=(int)SymbolInfoInteger(symbol,SYMBOL_DIGITS);
//--- a sell deal closes a buy position and the other way round
   string side=(type==DEAL_TYPE_SELL) ? "buy" : "sell";
   return("{"+JInt("v",1)
          +JInt("ticket",(long)deal)
          +JInt("position_id",pos_id)
          +JStr("symbol",symbol)
          +JStr("side",side)
          +JNum("volume",volume,2)
          +JNum("open_price",open_price,digits)
          +JNum("close_price",price,digits)
          +JInt("open_time_ms",open_ms)
          +JInt("close_time_ms",close_ms)
          +JNum("profit",profit,2)
          +JNum("commission",comm+open_comm,2)
          +JNum("swap",swp,2)
          +JNum("sl",(open_sl>0.0) ? open_sl : sl,digits)
          +JNum("tp",(open_tp>0.0) ? open_tp : tp,digits)
          +JNum("sl_close",sl,digits)
          +JNum("tp_close",tp,digits)
          +JStr("reason",ReasonText(reason))
          +JInt("magic",magic)
          +JStr("comment",comment)
          +JInt("account",AccountInfoInteger(ACCOUNT_LOGIN))
          +JStr("server",AccountInfoString(ACCOUNT_SERVER),true)
          +"}");
  }

//+------------------------------------------------------------------+
//| Write inbox\<deal>.tmp, then rename it to .json: the bridge only |
//| reads *.json, so it never sees a half-written file               |
//+------------------------------------------------------------------+
bool WriteEvent(const ulong deal,const string json)
  {
   string name=InpFolder+"\\inbox\\"+IntegerToString((long)deal);
   int h=FileOpen(name+".tmp",FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_COMMON,'\t',CP_UTF8);
   if(h==INVALID_HANDLE)
     {
      PrintFormat("Bridge: cannot write %s.tmp, error %d",name,GetLastError());
      return(false);
     }
   FileWriteString(h,json);
   FileClose(h);
   if(!FileMove(name+".tmp",FILE_COMMON,name+".json",FILE_COMMON|FILE_REWRITE))
     {
      PrintFormat("Bridge: cannot publish %s.json, error %d",name,GetLastError());
      return(false);
     }
   return(true);
  }

string ReadText(const string path)
  {
   int h=FileOpen(path,FILE_READ|FILE_TXT|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ,'\t',CP_UTF8);
   if(h==INVALID_HANDLE)
      return("");
   string text="";
   while(!FileIsEnding(h))
      text+=FileReadString(h);
   FileClose(h);
   return(text);
  }

//--- the next chunk of at most `width` characters, cut at a space where possible
string TakeLine(string &rest,const int width)
  {
   if(StringLen(rest)<=width)
     {
      string all=rest;
      rest="";
      return(all);
     }
   int cut=width;
   while(cut>width/2 && StringGetCharacter(rest,cut)!=' ')
      cut--;
   if(cut<=width/2)
      cut=width;
   string chunk=StringSubstr(rest,0,cut);
   rest=StringSubstr(rest,cut);
   StringTrimLeft(rest);
   return(chunk);
  }

void ShowReview(const string reply)
  {
   string verdict=JsonGet(reply,"verdict");
   string label=verdict;
   StringToUpper(label);
   color clr=clrDimGray;
   if(verdict=="good")
      clr=clrSeaGreen;
   else if(verdict=="acceptable")
      clr=clrDarkGoldenrod;
   else if(verdict=="poor")
      clr=clrFireBrick;
   ExtPanel.Line(2,StringFormat("#%s %s: %s (%s, %s ms)",JsonGet(reply,"ticket"),JsonGet(reply,"symbol"),label,
                                JsonGet(reply,"reviewer"),JsonGet(reply,"latency_ms")),clr);
   string rest=JsonGet(reply,"summary");
   for(int i=3; i<PANEL_LINES; i++)
      ExtPanel.Line(i,TakeLine(rest,WRAP_CHARS),clrBlack);
  }

void CheckBridge()
  {
   ulong now=GetTickCount64();
   if(now-g_last_status_ms<2000)
      return;
   g_last_status_ms=now;
   string status=ReadText(InpFolder+"\\status.json");
   long   age=(long)TimeGMT()-StringToInteger(JsonGet(status,"ts_ms"))/1000;
   if(status!="" && JsonGet(status,"online")=="true" && age<=6)
      ExtPanel.Line(0,"Bridge online: "+JsonGet(status,"reviewer")+", queue "+JsonGet(status,"queue"),clrSeaGreen);
   else
      ExtPanel.Line(0,"Bridge offline: closed trades wait in the inbox",clrDarkOrange);
  }

//+------------------------------------------------------------------+
//| Expert initialization                                            |
//+------------------------------------------------------------------+
int OnInit()
  {
   FolderCreate(InpFolder,FILE_COMMON);
   FolderCreate(InpFolder+"\\inbox",FILE_COMMON);
   FolderCreate(InpFolder+"\\outbox",FILE_COMMON);
   if(!ExtPanel.Create(0,"Claude Trade Bridge",0,20,20,470,175))
      return(INIT_FAILED);
   ExtPanel.Run();
   ExtPanel.Line(0,"Bridge: checking...",clrDimGray);
   ExtPanel.Line(1,"No trade closed since the panel started",clrDimGray);
   if(!EventSetMillisecondTimer(InpPollMs))
      return(INIT_FAILED);
   return(INIT_SUCCEEDED);
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   ExtPanel.Destroy(reason);
  }

void OnTick()
  {
  }

void OnChartEvent(const int id,const long &lparam,const double &dparam,const string &sparam)
  {
   ExtPanel.ChartEvent(id,lparam,dparam,sparam);
  }

//+------------------------------------------------------------------+
//| A deal was added: if it closed a position, hand it to the bridge |
//+------------------------------------------------------------------+
void OnTradeTransaction(const MqlTradeTransaction &trans,
                        const MqlTradeRequest &request,
                        const MqlTradeResult &result)
  {
   if(trans.type!=TRADE_TRANSACTION_DEAL_ADD || !HistoryDealSelect(trans.deal))
      return;
   long entry=HistoryDealGetInteger(trans.deal,DEAL_ENTRY);
   if(entry!=DEAL_ENTRY_OUT && entry!=DEAL_ENTRY_OUT_BY && entry!=DEAL_ENTRY_INOUT)
      return;
   if(InpMagic>=0 && HistoryDealGetInteger(trans.deal,DEAL_MAGIC)!=InpMagic)
      return;
   string symbol=HistoryDealGetString(trans.deal,DEAL_SYMBOL);
   string json=ClosedTradeJson(trans.deal);
   if(json!="" && WriteEvent(trans.deal,json))
      ExtPanel.Line(1,"Closed deal #"+IntegerToString((long)trans.deal)+" "+symbol+": sent for review",clrBlack);
  }

//+------------------------------------------------------------------+
//| Timer: bridge heartbeat and new reviews                          |
//+------------------------------------------------------------------+
void OnTimer()
  {
   CheckBridge();
   string names[];
   string found;
   long search=FileFindFirst(InpFolder+"\\outbox\\*.json",found,FILE_COMMON);
   if(search==INVALID_HANDLE)
      return;
   do
     {
      int n=ArraySize(names);
      ArrayResize(names,n+1);
      names[n]=found;
     }
   while(FileFindNext(search,found));
   FileFindClose(search);
   for(int i=0; i<ArraySize(names); i++)
     {
      string path=InpFolder+"\\outbox\\"+names[i];
      string reply=ReadText(path);
      if(reply=="")
         continue;
      ShowReview(reply);
      FileDelete(path,FILE_COMMON);
     }
  }
//+------------------------------------------------------------------+
