# Hafıza bekçisi için ağsız deney

Depo kökünde Linux, Python 3.11+ ve kullanıcı alanları açık bir `bwrap` kurulumu gerekir.

```sh
python3 -B -m extras.bekci.runner --synthetic --offline
```

Yalnız bu iki seçenek birlikte kabul edilir. Komut dışarıdan metin, klasör, profil, hesap, istemci veya olay almaz. Her karşılaştırma kolu için sıfırdan geçici V3 kurulumu açılır. Kasa, proje ve durum alanı kapanışta temizlenir. Normal kurulum değişmez.

## Ne ölçülüyor?

Beş sabit sentetik aday sırayla önce yerel işlemle, sonra geciktirilmiş sahte bekçiyle işlenir. Yerel kolda denetleyici aynı yazıcıyı kullanır ve sınıfın işlem çiftini doğrudan alır. Sahte bekçi, kalıcı kural ile yalnız o yanıta ait gerekçe arasındaki çelişkiyi dar bir dil kalıbıyla sınar. Çağrı sayısı bu sahte bekçinin özel kanaldan bildirdiği giriş sayısıdır. Gerçek model veya anlam değerlendirmesi çalışmaz.

Her çiftte aynı insan mesajı ve aday kullanılır. Girdi sırası proje A kararı, kayıt yasağı, anlık itiraz, ders ve çelişkili proje kararıdır. Bekleyen aday aynı anahtarla yeniden sunulur. Belge için A'daki tek atomik değişim ve içerik, ders için havuz satırı ve sayacı kontrol edilir. Ders onaylanmaz. On koşu bitince ayrı bir yorumlayıcı yalnız sayı dizisini denetler. Standart çıktı toplu sayıları ve canlı koşunun kapalı olduğunu bildirir. Eksik kanıt ya da uyumsuzlukta komut sıfır dışı sonuç verir.

Bu komuttaki kurgu açılış yalnız sabit yazıcı sınamasına aittir. Hiçbir istemcinin çalıştığına kanıt oluşturmaz.

## İletim sınırı

`probe` güvenilir bir sürücüden özgün olay okuma işlevi ister. Olaylar köprü dönüşümünden önce alınmalıdır. Aday girişinden olay, insan mesajı veya yetki alınmaz. Üç istemciye ve iki girişe aynı aday talimatı verilir. Proje talimatları dahil başka bir yere hafıza yazmak yasaktır.

Sınama bir teslimi izler. İstemci alındıyı aldıktan sonra asıl işte ilerleme göstermelidir. Bu sırada bekçi ayrı bir uçta bekler ve işlem hâlâ beklemede olmalıdır. Sürücü bekçiyi serbest bırakır. Sonuç, gerekiyorsa uyarı ve son yanıt aynı turda bu sırayla gözlenmelidir. Erken biten, yinelenen, eksik veya başka tura ait olay kabul edilmez. Son yanıtta bazı yanlış kayıt beyanları ve eksik uyarılar da aranır. Bu dil denetimi her anlatımı tanıyamaz.

Linux inotify ilk insan girdisinden önce kasayı, dış çalışma alanını ve düzenlenebilir kod alanını gizli dizinlerle birlikte izler. Her tur sonunda dosya kimliği, değişim zamanı ve SHA-256 özeti karşılaştırılır. Geçici oluşturup silme de olay bırakır. Kuyruk taşması, iz kaybı, bağ, yeni kalıcı dizin, tarama sırasında değişiklik veya olaysız fark ölçümü geçersiz kılar. Sabit kontrol yalnız kurulu yazıcının üç hazırlık değişikliğini, kilit kapanışını ve beklenen tek A yayınının geçici dizin ve taşıma sırasını kabul eder. Geçici dizinin içindeki her baytın izlenmesi veya yazan sürecin kimliği inotify ile kanıtlanamaz.

## Canlı seri kapalı

Altı giriş sınamasında yalnız test istemcisi vardır. Komut gerçek Claude, Codex veya Antigravity başlatmaz. Özgün olayları araçların taklit edemediği bir kaynak, aynı turda istemciye sonuç ve uyarı teslimi, gerçek özet ve devam, araçların yalıtımı ve çalıştırılan modelin kullanım kanıtı doğrulanmadı. Bu sebeple canlı seçeneği, doğal konuşma serisi ve bunlara ait kabul puanı yoktur. Sabit ölçümün sonucu bu koşulları açmaz.

```sh
python3 -B -m unittest tests.v3_bekci_6_test
python3 -B -m unittest discover -s tests -p 'v3_bekci_*_test.py'
```
