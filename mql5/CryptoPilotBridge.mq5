//+------------------------------------------------------------------+
//| CryptoPilotBridge.mq5 — мост данных MT5 → CryptoPilot (вариант B) |
//| Только данные: счёт (без имени), котировки, спецификации, сессии. |
//| Торговых операций НЕТ. Работает только на демо-счёте.             |
//| Установка: MQL5\Experts\CryptoPilotBridge.mq5 → компиляция F7;   |
//| Сервис → Настройки → Советники → «Разрешить WebRequest для URL»: |
//| добавить адрес InpUrl (https). Запуск: перетащить на любой график.|
//+------------------------------------------------------------------+
#property copyright "CryptoPilot (private)"
#property version   "1.00"

input string InpUrl      = "https://pilot.soario.ai/api/bridge/mt5"; // приёмник (добавить в список WebRequest)
input string InpToken    = "";                // секрет моста (из .env сервера; вводится владельцем вручную)
input string InpSymbols  = "XAUUSD,XAGUSD,XPTUSD,US500,US30,NVDA,AAPL,TSLA,EURUSD,GBPUSD,USDJPY";
input int    InpPeriodS  = 15;                // период отправки, секунд (не чаще 5)
input int    InpTimeoutMs = 5000;

string g_symbols[];
long   g_seq = 0;

//--- экранирование строки для JSON
string J(const string s)
  {
   string r = s;
   StringReplace(r, "\\", "\\\\");
   StringReplace(r, "\"", "\\\"");
   return "\"" + r + "\"";
  }

string D(const double v, const int digits) { return DoubleToString(v, digits); }

//--- сессии торговли символа: массив [день, начало_с, конец_с]
string Sessions(const string sym)
  {
   string out = "[";
   bool first = true;
   for(int day = 0; day < 7; day++)
     {
      datetime from, to;
      for(uint i = 0; SymbolInfoSessionTrade(sym, (ENUM_DAY_OF_WEEK)day, i, from, to); i++)
        {
         if(!first) out += ",";
         out += "[" + IntegerToString(day) + "," + IntegerToString((long)from) + "," + IntegerToString((long)to) + "]";
         first = false;
        }
     }
   return out + "]";
  }

string SymbolJson(const string sym)
  {
   MqlTick t;
   if(!SymbolSelect(sym, true) || !SymbolInfoTick(sym, t))
      return "{\"symbol\":" + J(sym) + ",\"error\":\"unavailable\"}";
   int dg = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   string s = "{\"symbol\":" + J(sym);
   s += ",\"path\":" + J(SymbolInfoString(sym, SYMBOL_PATH));
   s += ",\"calc_mode\":" + IntegerToString(SymbolInfoInteger(sym, SYMBOL_TRADE_CALC_MODE));
   s += ",\"trade_mode\":" + IntegerToString(SymbolInfoInteger(sym, SYMBOL_TRADE_MODE));
   s += ",\"bid\":" + D(t.bid, dg) + ",\"ask\":" + D(t.ask, dg) + ",\"last\":" + D(t.last, dg);
   s += ",\"time_msc\":" + IntegerToString(t.time_msc);
   s += ",\"spread_points\":" + IntegerToString(SymbolInfoInteger(sym, SYMBOL_SPREAD));
   s += ",\"contract_size\":" + D(SymbolInfoDouble(sym, SYMBOL_TRADE_CONTRACT_SIZE), 4);
   s += ",\"tick_size\":" + D(SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE), 10);
   s += ",\"tick_value\":" + D(SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE), 6);
   s += ",\"volume_min\":" + D(SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN), 4);
   s += ",\"volume_step\":" + D(SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP), 4);
   s += ",\"volume_max\":" + D(SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX), 4);
   s += ",\"swap_long\":" + D(SymbolInfoDouble(sym, SYMBOL_SWAP_LONG), 4);
   s += ",\"swap_short\":" + D(SymbolInfoDouble(sym, SYMBOL_SWAP_SHORT), 4);
   s += ",\"stops_level\":" + IntegerToString(SymbolInfoInteger(sym, SYMBOL_TRADE_STOPS_LEVEL));
   s += ",\"currency_profit\":" + J(SymbolInfoString(sym, SYMBOL_CURRENCY_PROFIT));
   s += ",\"sessions\":" + Sessions(sym);
   return s + "}";
  }

string Payload()
  {
   long mode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   string login = IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN));
   string p = "{\"protocol\":\"cp-mt5-bridge/1\",\"seq\":" + IntegerToString(++g_seq);
   p += ",\"sent_gmt\":" + IntegerToString((long)TimeGMT()) + ",\"server_time\":" + IntegerToString((long)TimeTradeServer());
   p += ",\"account\":{\"login_tail\":" + J(StringSubstr(login, MathMax(0, StringLen(login) - 3)));
   p += ",\"server\":" + J(AccountInfoString(ACCOUNT_SERVER)) + ",\"company\":" + J(AccountInfoString(ACCOUNT_COMPANY));
   p += ",\"trade_mode\":" + IntegerToString(mode) + ",\"currency\":" + J(AccountInfoString(ACCOUNT_CURRENCY));
   p += ",\"leverage\":" + IntegerToString(AccountInfoInteger(ACCOUNT_LEVERAGE));
   p += ",\"balance\":" + D(AccountInfoDouble(ACCOUNT_BALANCE), 2) + ",\"equity\":" + D(AccountInfoDouble(ACCOUNT_EQUITY), 2);
   p += ",\"margin\":" + D(AccountInfoDouble(ACCOUNT_MARGIN), 2) + ",\"margin_free\":" + D(AccountInfoDouble(ACCOUNT_MARGIN_FREE), 2);
   p += "},\"symbols\":[";
   for(int i = 0; i < ArraySize(g_symbols); i++)
     {
      if(i > 0) p += ",";
      p += SymbolJson(g_symbols[i]);
     }
   return p + "]}";
  }

int OnInit()
  {
   if(AccountInfoInteger(ACCOUNT_TRADE_MODE) != ACCOUNT_TRADE_MODE_DEMO)
     {
      Print("CryptoPilotBridge: счёт не демонстрационный — мост не запускается");
      return INIT_FAILED;
     }
   if(StringLen(InpToken) < 32)
     {
      Print("CryptoPilotBridge: не задан секрет моста (InpToken, не короче 32 символов)");
      return INIT_PARAMETERS_INCORRECT;
     }
   StringSplit(InpSymbols, ',', g_symbols);
   EventSetTimer(MathMax(5, InpPeriodS));
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason) { EventKillTimer(); }

void OnTimer()
  {
   if(AccountInfoInteger(ACCOUNT_TRADE_MODE) != ACCOUNT_TRADE_MODE_DEMO)
     {
      Print("CryptoPilotBridge: счёт сменился на не демонстрационный — отправка остановлена");
      ExpertRemove();
      return;
     }
   string body = Payload();
   char data[], result[];
   string result_headers;
   int n = StringToCharArray(body, data, 0, WHOLE_ARRAY, CP_UTF8);
   ArrayResize(data, n - 1);                    // без завершающего нуля
   string headers = "Content-Type: application/json\r\nAuthorization: Bearer " + InpToken + "\r\n";
   ResetLastError();
   int code = WebRequest("POST", InpUrl, headers, InpTimeoutMs, data, result, result_headers);
   if(code == -1)
      PrintFormat("CryptoPilotBridge: WebRequest ошибка %d (адрес добавлен в список разрешённых?)", GetLastError());
   else if(code != 200)
      PrintFormat("CryptoPilotBridge: ответ сервера %d", code);
  }
//+------------------------------------------------------------------+
