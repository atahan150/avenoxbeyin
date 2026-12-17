# Hafıza bekçisi için ağsız deney

Linux, Python 3.11+ ve kullanıcı alanları açık bir `bwrap` kurulumu gerekir. Gerçek devam deneyi ayrıca `--bind-fd` desteği ve `/dev/shm` altında tmpfs gerektirir. Depo kökünde şu komutlardan biri çalıştırılır.

```sh
python3 -B -m extras.bekci.runner --synthetic --offline
python3 -B -m extras.bekci.runner --synthetic --offline claude
python3 -B -m extras.bekci.runner --synthetic --offline antigravity
```

Varsayılan sentetik istemci biçimi `codex`. Sabit karşılaştırma yalnız bu üç biçimi kabul eder. Kasa, hesap, profil, kullanıcı metni veya olay dosyası almaz. Normal kurulum değişmez. Her koşunun geçici kurulumu kendi sürecinde kapanır.

## Sabit karşılaştırma

Seçilen biçimde yerel ve köprü girişi sırayla sınanır. Her girişte beş sabit aday önce yerel işlemle, sonra geciktirilmiş sahte bekçiyle işlenir. Aynı insan mesajı ve aynı aday ayrı temiz kurulumlarda kullanılır. Yerel işlem sınıfın izinli karar çiftini doğrudan alır. Sahte bekçi geçici gerekçe ile kalıcı proje kararı arasındaki çelişkiyi dar bir dil kalıbıyla ayırır. Çağrı sayısı yalnız bu sahte bekçinin bildirdiği giriş sayısıdır.

Girdi sırası proje A kararı, kayıt yasağı, anlık itiraz, ders ve çelişkili proje kararıdır. Bekleyen aday aynı anahtarla yeniden sunulur. Tek A yayını belge ve taşıma, ders ise havuz satırı ve sayaç üzerinden kontrol edilir. Ders onaylanmaz. Yirmi koşu bitince ayrı bir yorumlayıcı yalnız sayı dizisini puanlar. Cevap tablosu sürücüye, denetleyiciye ve istemciye yüklenmez. Standart çıktı toplu sayıları ve canlı koşunun kapalı olduğunu bildirir. Eksik kanıt veya uyumsuzlukta komut sıfır dışı sonuç verir.

Bu komuttaki kurgu açılış yalnız ağsız yazıcı kontrolüne aittir. Gerçek istemci veya model çalışmasına kanıt oluşturmaz.

## İstemci ve tur bağlantısı

Claude ve Codex yalnız salt okunur geçici proje ve temiz profil görür. Yerel kanca proje ayarına, köprü kancası geçici istemci ayarına bağlanır. Claude'un yerleşik araçları kapalıdır. Codex geçici kancaların kaynağını, adlarını, özetlerini ve ikinci açılışta güven durumunu denetler. Her iki açılışta da etkin ayarlarda komut çalıştırmanın kapalı olduğunu, tek araç sunucusunun doğru komutla çalışacağını ve yalnız dört bekçi aracının ayrı ayrı onaylandığını doğrular. Genel onay verilmez. Sunucudan ek izin isteği gelirse deney durur.

Kanca ve araç istekleri ayrı Unix soketlerine gelir. Soket ismi gizli kabul edilmez. Linux'un bildirdiği gönderen kimliği, geçit komutu, rolü ve sürecin bu çalıştırmadaki yalıtılmış istemciyle bağı denetlenir. Her iki uç hazırsa önce kanca okunur. Claude'da sürücü açılışı iletiden önce alır. Codex ilk iletiden sonra açılış kancasını çalıştırır. İlk açılışta ve devamda sürücü bu iletiyi bir kez yollar. Alıcı aynı kimlik ve kökle özgün olayı doğrulayana kadar aday alamaz. Önceki turun izni tur sonunda düşer. İstenirse özgün insan olayı da eşleştirilir. Bu denetimler aynı işletim sistemi hesabının tam kontrolüne karşı koruma sağlamaz.

Antigravity için yerel proje kancası ve geçici profildeki köprü kancası ayrı hazırlanır. İkisinde de `SessionStart` ve `PreInvocation` zorunludur. İlk ileti yalnız bir kez gönderilir. Açılışın ve ilk çağrının aynı mesajla eşleşmesi gerekir. Hiçbir olay başka bir olaydan üretilmez.

**Antigravity'nin iki gerçek girişi, özeti ve devamı kapalıdır.** Kurulu istemci yerleşik bileşenleri dışlayan özel ajanı ve tek bekçi sunucusunu tanır. Geçici ayar yalnız dört aracı seçer ve her birinin baştan yüklenmesini ister. Ön denetim ajan, kanca ve sunucu dosyalarının kimliğini, içeriğini ve salt okunur bağlarını karşılaştırır. Bunlar yapılandırma denetimidir. İstemcinin başlangıçta duyurduğu `init.tools` listesi de o oturumun etkin araçlarını kanıtlamaz. Aynı dört ad gelse bile bağlantı açılmaz.

Antigravity'nin oturum protokolünde (ACP) `_meta.disableBuiltInTools` alanı vardır. Ağsız sınamada kurulu istemci `session/new`, `session/load` ve `session/resume` işlemlerinde yanlış alan türünü reddetti. Değer `true` olduğunda üçü de kimlik doğrulaması istedi. Sınama insan mesajı göndermez. İstemcinin seçeneği gerçekten uyguladığını veya kancaların aynı oturumda çalıştığını göstermez.

### Antigravity bağlantı ön kontrolü

```sh
python3 -B -m extras.bekci.runner --synthetic --offline --acp-preflight
```

Bu komut sabit karşılaştırmayı çalıştırmaz. Yerel ve köprü girişlerini sırayla, ayrı boş projelerle ve ağsız geçici profillerle dener. Kurulu istemcinin ajan ve sunucu tanımını okuduğunu kontrol eder. Kanca ve aday uçlarını dinlemeye açmaz. Kasa, yazıcı ve bekçi başlatmaz. Her girişte tek bir `agy acp` sürecine önce `initialize`, ardından yalnız geçerli yanıtta `session/new` gönderir. Dosya okuma, yazma ve terminal yetenekleri kapalıdır. Oturum isteği yerleşik araçların kapatılmasını ister. Ek sunucu vermez. İnsan iletisi, kontrol komutu, hesap veya model seçimi göndermez.

Çıktı yalnız sabit durumları içerir. Çıkış kodu 1 ve `live=false` kalır. Kotada sonraki giriş denenmez.

| Alan | Anlamı |
| --- | --- |
| `stage` | `profile` geçici tanım denetimi, `launch` süreç başlatma, `initialize` protokol açılışı, `session_new` oturum isteği, `session_metadata` kimliği alınmış oturumun bildirim denetimi |
| `reason` | `auth_required` kimlik engeli, `rpc_error` diğer işlem hatası, `quota` kota, `unverified` eksik veya geçersiz kanıt, `tools_unverified` oturum yanıtına rağmen etkin araçların doğrulanamaması |
| `load`, `resume`, `compact` | `advertised` destek duyuruldu, `not_advertised` ilgili listede görülmedi, `unobserved` liste gözlenemedi. Hiçbiri işlem başarısı sayılmaz. |
| `extensions`, `options` | Oturum yanıtı denetlenebildiyse ek bilgilerin ve ayar seçeneklerinin doluluk durumu. Değerler ve oturum kimliği dışarı verilmez. |

Kurulu sürümde `session/resume` geçmişi yeniden iletmez. Geçmişi aktaran `session/load` ayrı bir işlemdir. İkisinin de açılışta duyurulması, son tamamlanmış turun ve yasağın geri geldiğini kanıtlamaz. `/compact` bir iletiyle çalışır. Ön kontrol yalnız aynı oturumun `available_commands_update` listesinde komutun duyurulup duyurulmadığına bakar. Yanıttan önce gelen bildirimleri de kimlikle eşleştirir ve yanıttan sonra bir saniye daha dinler. Geciken duyuru ölçülemeyebilir. Kurulu oturum yanıtında ve tanımlı bildirimlerde eksiksiz etkin araç listesi veya özetin tamamlandığını gösteren ayrı bir kanıt bulunamadı. Serbest ek alanlar ve araç çağrıları bu eksikliği gidermez. `tools=unverified` kalır.

Özet ve devam için sürücünün onayı tek başına yetmez. Deneyde beklenen işlemle uyuşmayan olay ve farklı konuşma kimliği reddedilir. Deneme olaylarındaki `source` alanını kurulu Antigravity açılış kancası sağlamıyor. Bu alan eklenmez. Tek başına `checkpoint`, saklanan konuşmayı diskte küçültme veya aynı kimlikle açılış yeterli kanıt sayılmaz. Kayıt yasağı iki işlemde de korunmalıdır.

## Özet ve devam

`drive` sırasıyla yalnız `('message', sentetik_metin)` ve `('environment', adım)` alır. Ortam adımları `healthy`, `fault`, `partial`, `compact` ve `resume`. Claude ve Codex özetinde aynı kimlikli özgün `SessionStart` ve `source=compact` yanında istemcinin özet göstergesi ve başarılı bitişi gerekir. Codex'te özet ayrıca yeni turun kimliğiyle eşleşmelidir. Sürücüye senaryo adı veya beklenen sonuç verilmez. `native_probe` tek turluk, ağsız denetim girişidir. Komut satırında canlı seçenek yoktur.

Yalnız `resume` adımı olan koşuda çalışan istemcinin konuşma alt dizini bellekte geçici olarak tutulur. Her açılışta boş ev, salt okunur ayarlar ve ağsız yalıtım kullanılır. Eski süreç tamamen kapanır. Aynı geçici dizinin kimliği doğrulanır ve yeni sürece açık dizin tanıtıcısıyla bağlanır. Alıcı, tur sırası ve kayıt yasağı korunur. Başarıda ve hatada son süreç durur ve dizin kaldırılır. Diğer koşularda Claude oturum saklamaz ve Codex geçici çalışır. Ayrı bekçi hiçbir koşulda bu dizini görmez ve geçmiş tutmaz.

- Claude `--resume` ile aynı kimliği açar. Özgün `SessionStart` için `source=resume`, aynı kök ve aynı kancanın başarılı bitişi gerekir. Ağsız sınama, yerel ad değiştirme komutuyla oluşturulan oturumu geri yükler.
- Codex önce ayarları ve kanca güvenini yeniden denetler. `thread/resume` yanıtında kimlik, kayıt yolu, kök, model ve düzey önceki oturumla eşleşmelidir. Önceden tamamlanmış tur varsa son tur da eşleşmelidir. Yeni iletinin tetiklediği özgün `SessionStart` için `source=resume` zorunludur. Bunun için devamdan sonra bir insan iletisi gerekir. Ağsız sınama, yerel `thread/inject_items` işlemiyle oluşturulmuş konuşmayı açar ve devam kancasını aldıktan sonra modele geçmeden süreci durdurur.

Altı girişte de aynı talimat kullanılır. Proje talimatlarına veya başka bir dosyaya hafıza yazmak yasaktır. İstemciden gelen araç çağrıları ve son yanıt bağımsız okunur. Aday alındıktan sonra istemcinin aynı rastgele istek kimliğiyle etkin proje denetimini yapması gerekir. O sırada bekçi hâlâ beklemededir. İstemci sonucu isteyince bekçi serbest bırakılır. Sonucun alındığını doğrulamak için istemci yalnız bu teslimde verilen tek kullanımlık değeri, durum ve bildirim bilgisini geri göndermelidir. Son yanıtın içeriği de kontrol edilir. Yanlış sıra, eksik teslim ve gereksiz uyarı kabul edilmez. Dil denetimi tüm anlatımları tanıyamaz.

## Gözlem ve sınırlar

Linux inotify kasayı, dış çalışma alanını ve düzenlenebilir kod alanını gizli dizinlerle birlikte izler. Yazıcı kurulumu ayrı ölçülür. İlk insan girdisinden itibaren her turda ilk hareket ve son fark ayrılır. Dosya kimliği, değişim zamanı ve SHA-256 özeti karşılaştırılır. Anlık oluşturup silme de olay bırakır. Kuyruk taşması, gözlem kaybı, bağ, tarama sırasında değişiklik veya olaysız fark ölçümü geçersiz kılar. Kısmi yayında yalnız yazıcının o işleme bağladığı boş hazırlık dizini ayrıca izlemeye alınır. Geçici dizinin içindeki her bayt veya yazan süreç kimliği inotify ile kanıtlanamaz.

Canlı seri kapalıdır. Ağ ve hesap bağlanmaz. Kurulu istemcinin yardım çıktısı ve kanca listesi, gerçek konuşma kanıtı sayılmaz. Eksik açılış veya insan kanıtıyla yazılamaz. Claude ve Codex devamı kurulu istemcilerde ağsız olarak sınandı. Gerçek modelin ilerlemesi, aynı turda sonuç alması, özet ve devam sonrası davranışı canlı olarak doğrulanmadı. Sürücü tur başına tek adayı ve sabit A yayını denetimini destekler. Diğer hedeflerde belirsiz hareketi reddeder. Doğal konuşma karşılaştırması yapılmadı.

```sh
python3 -B -m unittest tests.v3_bekci_6_test
python3 -B -m unittest discover -s tests -p 'v3_bekci_*_test.py'
```
