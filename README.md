# Spiderpot

Windows için üç masaüstü tuzağı, özelleştirilebilir kısayollar ve isteğe bağlı yerel kamera fotoğrafları.

## Windows x64 · 1.0.18 beta

[Windows sürümleri, kurucular ve SHA-256 değerleri](https://github.com/okayrulez/spiderpot/releases)

Kurucuyu çalıştırın. Önceden kurduysanız güncel sürüm aynı Windows kullanıcısının ayarlarını devralır. İlk kurulumda tercihlerinizi seçip **Kaydet ve Devam Et** düğmesine basın.

### iPhone’da canlı ekran

Hesabınızla bağlanmak için Windows’ta 1.0.16 veya sonrasını ve iPhone’da internet üzerinden bağlantıyı destekleyen sürümü kullanın. İki cihazın da internete erişmesi gerekir.

1. Windows’ta saatin yanındaki Spiderpot simgesine sağ tıklayıp **Dashboard aç → Telefon eşleştir** yolunu izleyin. 1.0.17’de `Spiderpot.exe --phone` da bu paneli açar. Bu komut paylaşımı başlatmaz.
2. **Google ile devam et** veya **Şifreyle giriş** üzerinden iPhone’da kullandığınız Spiderpot hesabını açın. Önceden doğruladığınız Windows bildirim adresini kullanmak istiyorsanız **Bu adresle devam et** seçeneğini kullanın. Bu seçenek yalnızca iPhone’daki hesapta da doğrulanmış adresle çalışır.
3. PC’de başka bir şeye basmanız gerekmez. Panelde **Hazır** yazar ve bilgisayar iPhone’da çevrimiçi görünür. iPhone’dan bağlandığınızda PC erişimi kendiliğinden açar, 10 dakika boyunca bağlı telefon kalmazsa yeniden kapatıp hazırda bekler. PC’nin açık ve uyanık olması gerekir. Yerel bağlantı noktası meşgulse hesapla internet aktarımı kullanılabilir. İlk görüntü beklenirken ve gönderilirken durum penceresi değişir.
4. Fare ve klavye kontrolü başlangıçta kapalıdır. İsterseniz PC’de **Bu erişim süresince aynı hesaba fare ve klavye izni ver** seçeneğini açın. Bu izin, erişimi açık bıraktığınız sürece aynı hesap yeniden bağlandığında da geçerlidir. İzin açıkken iPhone’dan **Ctrl+1 (Duvar kâğıdı)**, **Ctrl+2 (Siyah ekran)** ve **Ctrl+3 (Canlı masaüstü)** ekran modlarını doğrudan açabilir veya **F12 (Çık)** ile moddan çıkabilirsiniz.
5. PC’deki durum penceresinden **Kontrolü kapat** ile yalnızca kontrol iznini kaldırın veya **Uzaktan erişimi kapat** ile telefondan bağlanmayı tamamen engelleyin. Bu tercih, siz yeniden açana kadar saklanır. Hesaptan çıktığınızda veya uygulamayı kapattığınızda PC listeden kalkar.

PC, hesabınız açıkken adını, sertifika parmak izini, bağlantı noktasını ve varsa yerel IPv4 adreslerini 30 saniyede bir hesap hizmetine bildirir. Bilgisayar, son bildirimden sonra 2 saat listede kalır. Bu sürede PC uykudaysa veya kapalıysa iPhone bağlanırken yanıt alınamadığını bildirir. Her hesap bağlantısı için tek kullanımlık bir izin doğrulanır. Doğrudan bağlantı kurulamazsa hesap hizmeti şifreli verileri HTTPS üzerinden aktarır. Her iki yolda da TLS 1.3 oturumu iPhone ile PC arasında kurulur. Hesapla bağlantı kurmak modemde yönlendirme açmaz.

**İsteğe bağlı QR eşleştirmesi** için **QR seçenekleri** bölümünü açın. Hesap kullanmıyorsanız **Hesapsız QR erişimini aç** düğmesine basın. **QR oluştur** ile görüntülenen kodu iki dakika içinde okutun. Eski eşleşmeler korunur. QR bağlantısına hesap izni verilmez. QR ile bağlı bir telefona ayrıca kontrol izni verirseniz bu izin bağlantı kesildiğinde sona erer.

QR eşleştirmesi doğrudan bağlantı gerektirir. QR ile dışarıdan bağlanmak istiyorsanız genel IPv4 ve süreli UPnP destekleyen modemlerde **Ev modeminde 15 dk dış erişim aç** seçeneğini ayrıca onaylayabilirsiniz. Bu işlem yeni QR’a dış adresi ekler. Windows güvenlik duvarının TCP bağlantısına izin vermesi gerekir.

## Modlar ve simge

| Varsayılan kısayol | İşlev |
| --- | --- |
| **Ctrl+1** | Seçtiğiniz fotoğrafı ekranlarda açar ve fare girişlerini engeller. |
| **Ctrl+2** | Siyah ekran açar ve fare girişlerini engeller. |
| **Ctrl+3** | Mevcut ekran görünümünü değiştirmeden fare tuzağını etkinleştirir. |
| **F12** | Tuzağı ve fotoğraf çekimini durdurur. |

Kısayollar ayarlardan değiştirilebilir. Üç modda da kamera seçeneği açıksa fare veya klavye etkinliği fotoğraf çekimini tetikleyebilir. Yazılan metin ve tuş geçmişi saklanmaz. Ctrl+3, özgün çekirdekteki mevcut ekran modudur; masaüstünün görüntüsünü kaydetmez.

Uygulama simgesi şeffaf köşeli daire ve beyaz çemberdir. Sistem tepsisinde **pasifken kırmızı**, **tuzak aktifken yeşil** görünür. Simgeye sağ tıklayarak Ayarlar, Fotoğraflar, Tuzağı durdur ve Sistemi Tamamen Kapat seçeneklerine erişebilirsiniz. Kurulumun sol panelinde Noir görseli korunur.

Bu uygulama Windows oturum kilidinin yerine geçmez. Ctrl+Alt+Del gibi Windows güvenli ekranlarını engellemez. Bilgisayar güvenliği için Windows'un kendi oturum kilidini kullanın.

## Kamera ve veriler

- İlk kurulumda kamera seçeneği işaretli gelir. Fotoğraf çekimi, ayarları kaydederken onay verdiğinizde etkinleşir.
- Bekleme sırasında kamera açılmaz. Mikrofon ve video kaydı yoktur.
- Etkinlik fotoğrafları Windows hesabına bağlı DPAPI ile şifrelenir. Uygulama fotoğrafları internete göndermez.
- Tepsi menüsündeki **Fotoğraflar** bölümünden önizleme, dışa aktarma ve silme yapılır. Dışa aktarılan JPEG şifrelenmez.
- Varsayılan saklama 7 gündür; 1–30 gün seçilebilir. Uygulama açıkken süresi dolan kayıtlar temizlenir.
- Güncelleme eski masaüstü `Spiderpot_Yakalananlar` klasörünü silmez ve eski JPEG'leri kendiliğinden içeri aktarmaz.

[Gizlilik politikası](store/privacy-tr.txt)

Yalnız yetkili olduğunuz cihazlarda kullanın. Kamera kaydına girecek kişileri bilgilendirin ve gerekli izinleri alın.

## Kaynaktan çalıştırma ve derleme

Windows x64 ve Python 3.12:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe tools\build_assets.py
.\.venv\Scripts\python.exe Spiderpot.py --configure
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe tools\build_release.py
```

Çıktılar deponun bir üst dizinindeki `outputs` klasörüne yazılır. Derleme sırasında resmi Microsoft SDK BuildTools NuGet paketi indirilir; kurulan uygulama bağımlılık indirmez. Derleme günlüğü bir üst dizindeki `build` klasöründedir.

MSIX paketinde Store'da ayrılan kimlik ve yayıncı bilgileri kullanılmalıdır. Geliştirme kimliğiyle oluşturulan `Development.msix`, imzasız bir paketleme denemesidir; Microsoft Store'a gönderilmez ve normal kullanıcı kurulumu için önerilmez. EXE ve GitHub sürümü de Microsoft Store sertifikası almış değildir.

## 1.0.1

- Eski ve yeni sürümlerin birlikte çalışması giderildi; eski adlarla uyumlu tek-kopya kilidi eklendi.
- Sürümlü kalıcı kurulum ve tek otomatik başlangıç kaydı eklendi.
- Kırmızı/beyaz uygulama logosu ve aktifken yeşil tepsi simgesi korundu.
- Noir setup görseli korundu, yanıltıcı ilerleme çubuğu kaldırıldı.
- Çevrimdışı uygulama, kamera tercihi, şifreli kayıtlar ve fotoğraf yöneticisi eklendi.

Noir görselinin kaynak depoda bulunması, Microsoft Store dağıtım haklarının doğrulandığı anlamına gelmez. Store başvurusundan önce görsel hakları ayrıca değerlendirilmelidir.
