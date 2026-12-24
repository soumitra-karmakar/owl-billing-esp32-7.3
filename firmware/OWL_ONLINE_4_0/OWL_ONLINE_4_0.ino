#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <MFRC522.h>
#include <SPI.h>
#include <time.h>
#include "roots.h"
#include "security_config.h"
#include <WebServer.h>
#include <Preferences.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
// OWL ONLINE 4.0 - Connection settings
const char* AP_NAME = "OWL-ONLINE";
const char* AP_PASSWORD = "owl@0720";
const char* ADMIN_USER = "admin";
const char* DEFAULT_ADMIN_PASSWORD = "Soumitra@0720";
// Target: original ESP32, Arduino ESP32 core 2.0.17.
Adafruit_SSD1306 oled(128,64,32,33,17,16,21);
HardwareSerial gsm(2);
WebServer web(80);
Preferences prefs;
String ssid, pass, apn, mode, admin, hotspot;
String net="Searching", notice="Starting", callState="Idle", inbox, sent, calls, line, cmd, sms, sender;
String dataState="Not tested";
bool sim=false, registered=false, ready=false, busy=false, prompt=false, incomingSMS=false, screen=false;
int csq=99, gsmInitStage=0, poll=0, gprs=0;
uint32_t deadline=0,lastPoll=0,lastOLED=0;
String securityState="Starting", otpID, otpValue, otpMobile, smsID, cardChallenge;
uint32_t otpUntil=0, securityPoll=0;
bool privateSMS=false;
MFRC522 reader(5,22);
void logEntry(String &log,String entry) {
  log=entry+"\n"+log;
  if(log.length()>2400)log.remove(2400);
}
bool safe(String s,int maxLen) {
  if(!s.length()||s.length()>maxLen)return false;
  for(unsigned i=0;i<s.length();i++) {
    char c=s[i];
    if(c<32||c>126||c=='"'||c=='\\')return false;
  }
  return true;
}
bool numberOK(String s) {
  if(s.length()<3||s.length()>16)return false;
  for(int i=0;i<s.length();i++)if(!(isDigit(s[i])||(i==0&&s[i]=='+')))return false;
  return true;
}
String quote(String s) {
  int a=s.indexOf('"'),b=s.indexOf('"',a+1);
  return a>=0&&b>a?s.substring(a+1,b):"";
}
bool at(String s,uint32_t timeout=4000) {
  if(busy)return false;
  cmd=s;
  busy=true;
  deadline=millis()+timeout;
  gsm.println(s);
  if(!privateSMS)Serial.println("> "+s);
  return true;
}
void response(String s) {
  s.trim();
  if(incomingSMS) {
    incomingSMS=false;
    logEntry(inbox,sender+": "+s);
    notice="New SMS";
    return;
  }
  if(!s.length())return;
  if(!privateSMS)Serial.println(s);
  if(s.startsWith("+CMT:")) {
    sender=quote(s);
    incomingSMS=true;
    return;
  }
  if(s.startsWith("+CPIN:"))sim=s=="+CPIN: READY";
  if(s.startsWith("+CREG:")) {
    int p=s.indexOf(',');
    int v=s.substring(p>=0?p+1:s.indexOf(':')+1).toInt();
    registered=v==1||v==5;
    if(!registered)net="Searching";
  }
  if(s.startsWith("+CSQ:"))csq=s.substring(5).toInt();
  if(s.startsWith("+COPS:")&&registered&&quote(s).length())net=quote(s);
  if(s=="RING")callState="Incoming call";
  if(s.startsWith("+CLIP:")) {
    callState="Incoming "+quote(s);
    logEntry(calls,callState);
  }
  if(s=="NO CARRIER"||s=="BUSY"||s=="NO ANSWER") {
    callState="Idle";
    notice=s;
    if(cmd.startsWith("ATD")||cmd=="ATA")busy=false;
  }
  if(s.startsWith("+SAPBR:"))dataState=s;
  if(s=="RDY") {
    ready=false;
    registered=false;
    sim=false;
    gsmInitStage=0;
    busy=false;
    gprs=0;
  }
  if(s=="OK"&&busy) {
    busy=false;
    if(cmd=="AT")ready=true;
    else if(gsmInitStage<6)gsmInitStage++;
    else if(gprs) {
      gprs++;
      if(gprs==5) {
        gprs=0;
        notice="GPRS test finished";
      }
    }
    else if(cmd.startsWith("ATD")) {
      callState="Dialing";
      notice="Dial accepted";
    }
    else if(cmd=="ATH")callState="Idle";
    else if(cmd=="ATA")callState="Answered";
    else if(cmd.startsWith("AT+CMGS")) {
      notice="SMS submitted";
      if(!privateSMS)logEntry(sent,sms);
      else securityState="OTP SMS submitted";
      privateSMS=false;
      sms="";
      prompt=false;
    }
  }
  if(s=="ERROR"||s.startsWith("+CME ERROR")||s.startsWith("+CMS ERROR")) {
    busy=false;
    prompt=false;
    gprs=0;
    notice=s;
    if(privateSMS){privateSMS=false;sms="";securityState="OTP SMS failed";}
  }
}
void serviceGSM() {
  while(gsm.available()) {
    char c=gsm.read();
    if(c=='>'&&prompt) {
      gsm.print(sms);
      gsm.write(26);
      prompt=false;
      deadline=millis()+60000;
      line="";
    }
    else if(c=='\n') {
      if(line.length()||incomingSMS)response(line);
      line="";
    }
    else if(c!='\r'&&line.length()<512)line+=c;
  }
  if(busy) {
    if((int32_t)(millis()-deadline)>0) {
      if(prompt)gsm.write(27);
      busy=false;
      prompt=false;
      gprs=0;
      ready=false;
      registered=false;
      gsmInitStage=0;
      notice="GSM timeout";
      if(privateSMS){privateSMS=false;sms="";securityState="OTP SMS timeout";}
    }
    return;
  }
  if(millis()-lastPoll<1500)return;
  lastPoll=millis();
  if(!ready) {
    at("AT");
    return;
  }
  const char* setup[]= {
    "ATE0","AT+CMGF=1","AT+CLIP=1","AT+CNMI=2,2,0,0,0","AT+CREG=0","AT+COPS=3,0"
  };
  if(gsmInitStage<6) {
    at(setup[gsmInitStage]);
    return;
  }
  if(gprs) {
    switch(gprs) {
      case 1:at("AT+SAPBR=3,1,\"CONTYPE\",\"GPRS\"");
      break;
      case 2:at("AT+SAPBR=3,1,\"APN\",\""+apn+"\"");
      break;
      case 3:at("AT+SAPBR=1,1",85000);
      break;
      case 4:at("AT+SAPBR=2,1");
      break;
    }
    return;
  }
  const char* queries[]= {
    "AT+CPIN?","AT+CREG?","AT+CSQ","AT+COPS?"
  };
  at(queries[poll++%4]);
}
String esc(String s) {
  String o;
  for(unsigned i=0;i<s.length();i++) {
    char c=s[i];
    if(c=='"'||c=='\\')o+='\\';
    if(c=='\n')o+="\\n";
    else if(c>=32)o+=c;
  }
  return o;
}
String field(String k,String v) {
  return "\""+k+"\":\""+esc(v)+"\"";
}
bool auth() {
  if(web.authenticate(ADMIN_USER,admin.c_str()))return true;
  web.requestAuthentication();
  return false;
}
#include "dashboard.h"
void action() {
  if(!auth())return;
  if(web.header("X-OWL")!="1") {
    web.send(403,"text/plain","Forbidden");
    return;
  }
  String t=web.arg("type"),n=web.arg("number"),m=web.arg("message"),reply="Accepted";
  if(t=="wifi") {
    ssid=web.arg("ssid");
    pass=web.arg("password");
    prefs.putString("ssid",ssid);
    prefs.putString("pass",pass);
    WiFi.begin(ssid.c_str(),pass.c_str());
    reply="Connecting to Wi-Fi";
  }
  else if(t=="mode") {
    String v=web.arg("mode");
    if(v=="auto"||v=="wifi"||v=="gsm") {
      mode=v;
      prefs.putString("mode",mode);
    }
    else reply="Invalid mode";
  }
  else if(t=="clear") {
    inbox="";
    sent="";
    calls="";
  }
  else if(t=="password") {
    String p=web.arg("password");
    if(p.length()<10||p.length()>64)reply="Use 10 to 64 characters";
    else {
      admin=p;
      prefs.putString("admin",admin);
      reply="Password changed; sign in again";
    }
  }
  else if(t=="restart") {
    web.send(200,"text/plain","Restarting");
    delay(150);
    ESP.restart();
    return;
  }
  else if(busy||!ready||gsmInitStage<6||gprs)reply="GSM busy or initializing; retry";
  else if(t=="gprs") {
    String a=web.arg("apn");
    if(!safe(a,80))reply="Invalid APN";
    else if(!registered)reply="Network not registered";
    else {
      apn=a;
      prefs.putString("apn",apn);
      gprs=1;
      dataState="Testing";
    }
  }
  else if(t=="answer")at("ATA",10000);
  else if(t=="hangup")at("ATH");
  else if(t=="call"||t=="sms") {
    if(!registered)reply="Network not registered";
    else if(!numberOK(n))reply="Invalid number";
    else if(t=="call") {
      at("ATD"+n+";",30000);
      logEntry(calls,"Outgoing "+n);
    }
    else if(!safe(m,160))reply="Use plain English text, no quotes or backslashes";
    else {
      sms=m;
      prompt=true;
      at("AT+CMGS=\""+n+"\"",10000);
      reply="SMS queued";
    }
  }
  else reply="Unknown action";
  web.send(200,"text/plain",reply);
}
bool securityRequest(const char* path, JsonDocument &doc, const String &body="") {
  if(WiFi.status()!=WL_CONNECTED || time(nullptr)<1700000000 || strlen(DEVICE_SECRET)<32) return false;
  WiFiClientSecure client; client.setCACert(ROOT_CA); client.setHandshakeTimeout(3);
  HTTPClient http; http.setConnectTimeout(2000); http.setTimeout(2500);
  if(!http.begin(client,String(STORE_URL)+path))return false;
  http.addHeader("Authorization",String("Bearer ")+DEVICE_SECRET);
  int code;
  if(body.length()){http.addHeader("Content-Type","application/json");code=http.POST(body);}else code=http.GET();
  bool ok=code==200 && !deserializeJson(doc,http.getString()); http.end(); return ok;
}
void serviceSecurity(){
  if(otpUntil && (int32_t)(millis()-otpUntil)>=0){otpValue="";otpUntil=0;}
  if(!busy && millis()-securityPoll>=3500){
    securityPoll=millis();
    StaticJsonDocument<768> d;
    if(securityRequest("/api/rfid/status",d)){
      cardChallenge=d["challenge"]|"";
      securityState=(d["locked"]|false)?"Locked":(cardChallenge.length()?"Tap RFID card":"Ready");
    }else {cardChallenge="";securityState="Security offline";}
    d.clear();
    if(securityRequest("/api/owl/otp",d)){
      String id=d["challenge"]|"";
      if(id.length() && id!=otpID){otpID=id;otpValue=d["otp"]|"";otpMobile=d["mobile"]|"";otpUntil=millis()+1000UL*(d["remaining"]|0);}
      if(!id.length()){otpValue="";otpUntil=0;}
    }
  }
  if(otpValue.length()==6 && otpID!=smsID && !busy && ready && gsmInitStage>=6 && registered && !gprs && numberOK(otpMobile)){
    sms="Your OWL STORE login OTP is "+otpValue+". Do not share this code.";
    privateSMS=true;prompt=true;smsID=otpID;at("AT+CMGS=\""+otpMobile+"\"",10000);
  }
  if(reader.PICC_IsNewCardPresent() && reader.PICC_ReadCardSerial()){
    String uid;for(byte i=0;i<reader.uid.size;i++){if(reader.uid.uidByte[i]<16)uid+="0";uid+=String(reader.uid.uidByte[i],HEX);}uid.toUpperCase();reader.PICC_HaltA();reader.PCD_StopCrypto1();
    if(cardChallenge.length() && !busy){StaticJsonDocument<256> d;String body="{\"uid\":\""+uid+"\",\"challenge\":\""+cardChallenge+"\"}";securityState=securityRequest("/api/rfid/device",d,body)?"Card approved":"Card rejected";cardChallenge="";}
  }
}

void setup() {
  Serial.begin(115200);
  SPI.begin(18,19,23,5); reader.PCD_Init();
  configTime(0,0,"pool.ntp.org","time.nist.gov");
  gsm.begin(9600,SERIAL_8N1,26,25);
  screen=oled.begin(SSD1306_SWITCHCAPVCC);
  prefs.begin("owlgsm",false);
  ssid=prefs.getString("ssid","");
  pass=prefs.getString("pass","");
  apn=prefs.getString("apn","airtelgprs.com");
  mode=prefs.getString("mode","auto");
  if (!prefs.getBool("login31", false)) {
    prefs.putString("admin", DEFAULT_ADMIN_PASSWORD);
    prefs.putBool("login31", true);
  } admin=prefs.getString("admin", DEFAULT_ADMIN_PASSWORD);
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAP(AP_NAME, AP_PASSWORD);
  Serial.print("Hotspot IP: ");
  Serial.println(WiFi.softAPIP());
  if(ssid.length())WiFi.begin(ssid.c_str(),pass.c_str());
  const char* headers[]= {
    "X-OWL"
  };
  web.collectHeaders(headers,1);
  web.on("/",HTTP_GET,[] {
    if(auth())web.send_P(200,"text/html",PAGE);
  });
  web.on("/action",HTTP_POST,action);
  web.on("/status",HTTP_GET,[] {
    if(!auth())return;String s="Network: "+net+" | SIM: "+(sim?"Ready":"Waiting")+"\nSignal: "+String(csq)+"/31\nCall: "+callState+"\nWi-Fi: "+(WiFi.status()==WL_CONNECTED?WiFi.localIP().toString():"Disconnected")+"\nMode: "+mode+" | GPRS: "+dataState+"\nSecurity: "+securityState+"\nFree RAM: "+String(ESP.getFreeHeap())+"\n"+notice;web.send(200,"application/json","{"+field("status",s)+","+field("inbox",inbox)+","+field("sent",sent)+","+field("calls",calls)+"}");
  });
  web.begin();

}
void loop() {
  serviceGSM();
  web.handleClient();
  serviceSecurity();
  if(screen&&millis()-lastOLED>500) {
    lastOLED=millis();
    oled.clearDisplay();
    oled.setTextSize(1);
    oled.setTextColor(SSD1306_WHITE);
    oled.setCursor(0,0);
    if(otpValue.length()){oled.println("OWL STORE LOGIN");oled.setTextSize(3);oled.println(otpValue);oled.setTextSize(1);oled.println("Check your SMS");oled.display();return;}
    oled.println("OWL ONLINE 4.0");
    oled.println(net.substring(0,20));
    oled.println(WiFi.status()==WL_CONNECTED?"WiFi: Connected":"WiFi: Offline");
    oled.println(securityState.substring(0,21));
    oled.println(callState!="Idle"?callState.substring(0,20):"GSM idle");
    oled.println("192.168.4.1");
    oled.display();
  }
  delay(1);
}
