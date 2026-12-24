# Seçici kayıt

Seçici kayıt, ajanların hafızaya yalnız açık ve doğrulanmış kayıtları yazmasını sağlayan isteğe bağlı bir kiptir. Kasa sahibi açar. Ayar yapılmamış kurulumlar ve bilinçli olarak kapatılmış kurulumlar eski davranışı korur. Okuma sıklığı, bağlam bütçesi, saat ayarı ve eşitleme bu seçimden bağımsızdır. Kip yeni model, servis, kanca veya mesaj başına komut eklemez.

## Açma ve kapatma

Seçici kip yerel web arayüzündeki **Seçici kayıt ayarları** bölümünden açılır ve kapatılır (`python beyin.py web`). Ayar makineye özgü durum dizininde, `state/selective/` altında tutulur. Kasada yalnız küçük bir eşleşme işareti (`.beyin-note-write/selective.json`) bulunur. `.beyin-preferences.json` değişmez.

| Kip | Davranış |
| --- | --- |
| Ayarsız | Eski yazım yolları olduğu gibi çalışır. |
| `off` | Bilinçli kapatma. Eski yazım yolları açılır, seçici başvurular geçersiz olur, bekleyen öneriler yayımlanmaz. |
| `on` | Ajan yazıları yalnız `python beyin.py selective-write` üzerinden, oturum, yasak, kapsam ve süre denetimiyle yapılır. Ajanın kendi çıkardığı dersler yalnız **Hafıza Önerileri** havuzuna girer ve insan onayına kadar normal hafızaya, aramaya ve ajan bağlamına girmez. |
| `config_error` | Ayar ya da işaret okunamıyor, bozuk veya tek tarafı kayıp. Yönetilen yazılar durur, okuma ve asıl iş sürer. Bozuk ayar eski serbest davranışı açmaz. |

Ajanların karar tablosu ortak `beyin` becerisinin “Seçici kayıt” bölümündedir.

## Paket işlemleri önce kapatma ister

Seçici kip açıkken (`on`) veya ayar bozukken (`config_error`) kurulu girişte `python beyin.py update`, `rollback` ve `recover` `invalid_request` ile reddedilir. Güncellemeden veya önceki pakete dönmeden önce seçici kaydı web arayüzündeki **Seçici kayıt ayarları** bölümünden bilinçli olarak kapat (`off`). Ayar bozuksa önce aynı bölümden kurtar. Kapatma bekleyen önerileri gizler ve seçici başvuruları geçersiz kılar. Uyumlu pakete döndükten sonra aynı bölümden yeniden açılır. Yeniden açma yeni bir ayar nesli başlatır, eski nesille verilmiş istekler geçerli sayılmaz ve önceden yayımlanmış kaynaklar ikinci kez yayımlanmaz.

Kasa yolu farklı yazıldığında (`..` içeren yol, bağlantılı durum dizini, macOS `/var` ile `/private/var` farkı) seçici kimlik doğrulanamaz. Hiç ayarlanmamış kurulum bu durumda eski yolla çalışmayı sürdürür. Ayarlanmış veya tek tarafı kaybolmuş kurulum her yazımda `config_error` verir.

## Önceki pakete dönüş

`rollback` seçici veriyi silmez, taşımaz ve eski kuyruğa eklemez. Yine de önceki paket seçici kipi tanımaz:

- Önceki motor seçici yasağı uygulamaz. Ajanlar eski yazım yollarını yeniden kullanabilir.
- Eski kuyruk veya eski kurtarma günlüğünde bekleyen işler yeniden çalışabilir. Web arayüzü bunu ayar ekranında ayrıca bildirir.
- Hafıza Önerileri havuzu görünmez ve süresi dolan öneriler temizlenmez.

Uyumlu pakete yeniden yükseltildiğinde yayımlanmış kaynaklar doğrulanır, aynı istekler tekrar yayımlanmaz, ilk bitiş zamanları korunur ve süresi geçen öneriler ilk uygun çalışmada temizlenir. Sessiz veri taşıma, geçmiş temizleme ve yedekten içerik canlandırma yoktur. Aynı kasada karışık sürüm, bağımsız cihaz veya tam durum kaybında koruma varsayılmaz.

## Sınırlar

Ajanın yanlış anlam beyanı, kasaya doğrudan dosya yazısı, aynı hesapla web oturumunu kullanan süreç, dış editör yarışı, kaybolan olay, saat geri alınması ve dış günlükler mutlak güvence dışındadır. Önceden açık bağımsız istemci transkriptleri, kabuk geçmişi ve istemcilerin kendi hafızaları bu kipin yönetiminde değildir. Fiziksel temizlik yedeklerden veya disk bloklarından adli silme garantisi vermez. Sentetik sınavlar gerçek modelin niyeti doğru anlayacağını göstermez. Gerçek istemci kabulü ayrıca yapılır.

## Geliştirici sınavları

Kurulu paket, sızıntı ve geri dönüş sınavı sabit bir taban paketi ister. Taban dışa verilmezse yalnız eski paket alt sınavları gerekçeyle atlanır.

```bash
BASE_ZIP=/mutlak/yol/base.zip python -m unittest discover -s tests -p 'v3_selection_installed_test.py' -v
python scripts/run_v3_tests.py --jobs 1 --bounded-internal
```

`--bounded-internal` yerel iki işlik bütçedir. `--jobs 1` ile çalışır, her modül sürecine `BEYIN_V3_TEST_MAX_ACTIVE=2` iletir. Eşdeğer yarış sınavları aynı çağrı sayısını ve doğrulamaları iki işçiyle korur. En az üç eşzamanlı katılımcı gerektiren stres sınavları tam kimlik ve gerekçeyle “Çalıştırılmadı” olarak listelenir ve varsayılan koşuda aynen çalışır. Bu durumda geniş stres kabulü açık kalır.
