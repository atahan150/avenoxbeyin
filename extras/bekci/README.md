# Hafıza bekçisi için ağsız deney

Linux, Python 3.11+ ve kullanıcı alanları açık bir `bwrap` kurulumu gerekir. Depo kökünde şu komutlardan biri çalıştırılır.

```sh
python3 -B -m extras.bekci.runner --synthetic --offline
python3 -B -m extras.bekci.runner --synthetic --offline claude
python3 -B -m extras.bekci.runner --synthetic --offline antigravity
```

Varsayılan sentetik istemci biçimi `codex`. Komut yalnız bu üç biçimi kabul eder. Kasa, hesap, profil, kullanıcı metni veya olay dosyası almaz. Normal kurulum değişmez. Her koşunun geçici kurulumu kendi sürecinde kapanır.

## Sabit karşılaştırma

Seçilen biçimde yerel ve köprü girişi sırayla sınanır. Her girişte beş sabit aday önce yerel işlemle, sonra geciktirilmiş sahte bekçiyle işlenir. Aynı insan mesajı ve aynı aday ayrı temiz kurulumlarda kullanılır. Yerel işlem sınıfın izinli karar çiftini doğrudan alır. Sahte bekçi geçici gerekçe ile kalıcı proje kararı arasındaki çelişkiyi dar bir dil kalıbıyla ayırır. Çağrı sayısı yalnız bu sahte bekçinin bildirdiği giriş sayısıdır.

Girdi sırası proje A kararı, kayıt yasağı, anlık itiraz, ders ve çelişkili proje kararıdır. Bekleyen aday aynı anahtarla yeniden sunulur. Tek A yayını belge ve taşıma, ders ise havuz satırı ve sayaç üzerinden kontrol edilir. Ders onaylanmaz. Yirmi koşu bitince ayrı bir yorumlayıcı yalnız sayı dizisini puanlar. Cevap tablosu sürücüye, denetleyiciye ve istemciye yüklenmez. Standart çıktı toplu sayıları ve canlı koşunun kapalı olduğunu bildirir. Eksik kanıt veya uyumsuzlukta komut sıfır dışı sonuç verir.

Bu komuttaki kurgu açılış yalnız ağsız yazıcı kontrolüne aittir. Gerçek istemci veya model çalışmasına kanıt oluşturmaz.

## İstemci ve tur bağlantısı

Claude ve Codex yalnız salt okunur geçici proje ve temiz profil görür. Yerel kanca proje ayarına, köprü kancası geçici istemci ayarına bağlanır. Claude'un yerleşik araçları kapalıdır. Codex geçici kancaların kaynağını, adlarını, özetlerini ve ikinci açılışta güven durumunu denetler. Her iki açılışta da etkin ayarlarda komut çalıştırmanın kapalı olduğunu, tek araç sunucusunun doğru komutla çalışacağını ve yalnız dört bekçi aracının ayrı ayrı onaylandığını doğrular. Genel onay verilmez. Sunucudan ek izin isteği gelirse deney durur.

Kanca ve araç istekleri ayrı Unix soketlerine gelir. Soket ismi gizli kabul edilmez. Linux'un bildirdiği gönderen kimliği, geçit komutu, rolü ve sürecin bu çalıştırmadaki yalıtılmış istemciyle bağı denetlenir. Her iki uç hazırsa önce kanca okunur. Claude ve Codex için sürücü insan mesajını yerinde denetler, sonra gönderir. İstenirse özgün insan olayı da eşleştirilir. Bu denetimler aynı işletim sistemi hesabının tam kontrolüne karşı koruma sağlamaz.

Antigravity akışında ilk insan iletisi yalnız bir kez gönderilir. Açılışta aynı ileti, özgün SessionStart ve her turda ilk PreInvocation doğrulanana kadar aday yetkisi verilmez. Hiçbir olay başka bir olaydan üretilmez. Kurulu Antigravity'de yerleşik araçların aynı kancayı çalıştırmasını engelleyen bir ayar doğrulanamadı. Bu nedenle iki gerçek giriş de kapalıdır. Yalnız yalıtılmış yardım komutu ve sentetik sınamalar çalışır.

`drive` sırayla yalnız `('message', sentetik_metin)` ve `('environment', adım)` alır. Ortam adımları `healthy`, `fault`, `partial`, `compact` ve `resume`. Claude ve Codex özetinde aynı kimlikli özgün `SessionStart` ve `source=compact` yanında istemcinin özet göstergesi ve başarılı bitişi gerekir. Codex'te özet ayrıca yeni turun kimliğiyle eşleşmelidir. Kalıcı oturum tutulmadığı için gerçek `resume` üçünde de kapalıdır. Antigravity'de gerçek `compact` da kapalıdır. Desteklenmeyen adımlar ilk mesajdan önce reddedilir. Sürücüye senaryo adı veya beklenen sonuç verilmez. `native_probe` tek turluk, ağsız denetim girişidir. Komut satırında canlı seçenek yoktur.

Altı girişte de aynı talimat kullanılır. Proje talimatlarına veya başka bir dosyaya hafıza yazmak yasaktır. İstemciden gelen araç çağrıları ve son yanıt bağımsız okunur. Aday alındıktan sonra istemcinin aynı rastgele istek kimliğiyle etkin proje denetimini yapması gerekir. O sırada bekçi hâlâ beklemededir. İstemci sonucu isteyince bekçi serbest bırakılır. Sonucun alındığını doğrulamak için istemci yalnız bu teslimde verilen tek kullanımlık değeri, durum ve bildirim bilgisini geri göndermelidir. Son yanıtın içeriği de kontrol edilir. Yanlış sıra, eksik teslim ve gereksiz uyarı kabul edilmez. Dil denetimi tüm anlatımları tanıyamaz.

## Gözlem ve sınırlar

Linux inotify kasayı, dış çalışma alanını ve düzenlenebilir kod alanını gizli dizinlerle birlikte izler. Yazıcı kurulumu ayrı ölçülür. İlk insan girdisinden itibaren her turda ilk hareket ve son fark ayrılır. Dosya kimliği, değişim zamanı ve SHA-256 özeti karşılaştırılır. Anlık oluşturup silme de olay bırakır. Kuyruk taşması, gözlem kaybı, bağ, tarama sırasında değişiklik veya olaysız fark ölçümü geçersiz kılar. Kısmi yayında yalnız yazıcının o işleme bağladığı boş hazırlık dizini ayrıca izlemeye alınır. Geçici dizinin içindeki her bayt veya yazan süreç kimliği inotify ile kanıtlanamaz.

Canlı seri kapalıdır. Ağ ve hesap bağlanmaz. Kurulu istemcinin yardım çıktısı ve kanca listesi, gerçek konuşma kanıtı sayılmaz. Eksik açılış veya insan kanıtıyla yazılamaz. Araçların kancaları taklit edemediği, gerçek modelin ilerlediği, sonucu aynı turda aldığı, özet ve devamın gerçekleştiği henüz canlı olarak doğrulanmadı. Sürücü tur başına tek adayı ve sabit A yayını denetimini destekler. Diğer hedeflerde belirsiz hareketi reddeder. Doğal konuşma karşılaştırması yapılmadı.

```sh
python3 -B -m unittest tests.v3_bekci_6_test
python3 -B -m unittest discover -s tests -p 'v3_bekci_*_test.py'
```
