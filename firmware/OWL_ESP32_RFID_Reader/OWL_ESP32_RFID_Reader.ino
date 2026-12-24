#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <SPI.h>
#include <MFRC522.h>
#include <time.h>
const char* WIFI_SSID="YOUR_WIFI";
const char* WIFI_PASSWORD="YOUR_PASSWORD";
const char* URL="https://YOUR_DOMAIN/api/rfid/device";
const char* DEVICE_SECRET="YOUR_RENDER_SECRET";
// Paste the trusted root CA PEM for your website's certificate chain here.
const char* ROOT_CA=R"PEM(
PASTE_ROOT_CA_PEM_HERE
)PEM";
MFRC522 reader(5,22);
void setup(){ Serial.begin(115200); SPI.begin(18,19,23,5); reader.PCD_Init(); WiFi.mode(WIFI_STA); WiFi.begin(WIFI_SSID,WIFI_PASSWORD); configTime(0,0,"pool.ntp.org","time.nist.gov"); }
void loop(){
 if(!reader.PICC_IsNewCardPresent() || !reader.PICC_ReadCardSerial()){delay(50);return;}
 String uid; for(byte i=0;i<reader.uid.size;i++){char b[3];snprintf(b,sizeof(b),"%02X",reader.uid.uidByte[i]);uid+=b;}
 reader.PICC_HaltA();reader.PCD_StopCrypto1();Serial.println("Card UID: "+uid);
 if(WiFi.status()!=WL_CONNECTED || time(nullptr)<1700000000){Serial.println("WiFi/time not ready");return;}
 WiFiClientSecure client;client.setCACert(ROOT_CA);HTTPClient http;
 if(http.begin(client,URL)){http.setTimeout(5000);http.addHeader("Content-Type","application/json");http.addHeader("Authorization",String("Bearer ")+DEVICE_SECRET);int code=http.POST(String("{\"uid\":\"")+uid+"\"}");Serial.printf("HTTP %d\n",code);http.end();}
 delay(700);
}
