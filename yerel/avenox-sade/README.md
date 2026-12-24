# Yerel sade katman (kişisel kurulum, PR kapsamı dışında)

Bu klasör, bekçi çekirdeğini (`extras/bekci`) bu makinedeki Claude Code, Codex ve
Antigravity oturumlarına bağlayan yerel katmanın kayıtlı kopyasıdır. Ana projeye gönderilecek
PR'a girmez; kişisel yollar ve Türkçe ortak kurallar içerir.

Kurulu konum: `~/.local/share/avenox-sade/bin` (+ `~/.local/bin/hafiza` bağlantısı,
`~/.codex/kancalar/claude-hafiza.py` açılış kancası girişi). `template/` ve `scripts/beyin_v3.py`
kurulu kopyaları bu deponun aynı yollarıyla birebirdir.

| Dosya | Görev |
|---|---|
| `bin/hafiza` | `durum`, `ara`, `arsiv`, `kararlar`, `oneriler`, `oneri-ret`, `oneri-kabul`, `tasi`, `durdur`, `oner` komutları |
| `bin/yonet.py` | Bekçi oturumu (Opus), araçlar, kayıt/düzenleme/arşiv/birleştir/geri getir |
| `bin/fihrist.py` | Salt okunur açılış fihristi (yakın seviye / üst seviyeler, 9.000 birim sınırı) |
| `bin/baglam.py` | Oturumun son kullanıcı mesajları ve kayıt yasağı kilidi |
| `bin/istemci.py` | Yalıtılmış `claude -p` çağrısı ve sır süzgeci |
| `bin/kopru.py` | Codex ve Gemini için avenox MCP köprüsü |
| `bin/koru.py` | Hafıza dosyalarına doğrudan yazmayı engelleyen koruma kancası |
| `bin/araclar.py` | Araç tablosu (ad, alanlar, izinler); araç bilgisinin tek yeri |
| `bin/notlar.py` | Not okuma/yazma ve arşiv sayılma kuralı |
| `bin/ara.py` | Kapsamla yeniden sıralanan not araması (`ara`, `arsiv_ara`) |
| `bin/aktar.py`, `bin/aktar_envanter.py` | Eski hafızayı bekçi deposuna aktarma (kuru koşu, uygula, geri alma) |
| `bin/kes.py` | Yazma dondurması (`dondur`, `coz`) ve kesme (`kes`) / tek adımda geri dönüş (`geri <yedek>`) |
| `bin/havuz.py` | Öneri havuzu: bütün projelerin önerileri tek listede, sahibin kabul/ret kararları |
| `bin/tasi.py` | Klasör adı değişimi: notların, kararların ve önerilerin proje yolunu yedekli taşır |
| `bin/olc.py` | Taşıma sonrası ölçümler |
| `bin/ayar.py` | İstemci ayarlarını ve ortak talimat bölümünü kurar / geri alır |
| `kancalar/claude-hafiza.py` | Açılış kancası giriş noktası |

Kurulu kopya ile bu klasör arasında fark kalmamalı. Değişiklik önce burada yapılıp
kaydedilir. Kurulum yalnız `kes.py kes` ile yapılır: kurulu `bin`e dosyaları kopyalar, ortak
talimatın iki satırını değiştirir, obsidian becerilerini kapatır, MCP izinlerini ekler, Codex ve Antigravity açılış kancalarını iki parçaya (`--near` / `--above`)
böler ve dondurmayı kaldırır. Yeniden koşuya dayanıklıdır: zaten yapılmış adıma dokunmaz. Önceki her hal `state/kes-yedek/<zaman>/` altındaki `yedek.json`
defterine yazılır; `kes.py geri <yedek>` hepsini tek adımda geri alır (dondurmayı yeniden açmaz).
