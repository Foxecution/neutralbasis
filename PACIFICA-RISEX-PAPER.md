# Pacifica × RISEx paper testi

Amaç: Pacifica ve RISEx arasında, ücretler düşüldükten sonra net kâr eden çiftleri 30 gün boyunca **paper** olarak sınamak. Gerçek emir, anahtar ve imza yoktur. Yalnızca public piyasa verisi okunur; dolumlar, ücretler, funding ve PnL simüle edilir.

Test kendi pilotunda çalışır:
- **Port:** 18766.
- **Veri:** `%USERPROFILE%\nb-pacrise\data`.
- **Dokunulmayanlar:** Ana motor (8765) ve kapsam pilotu (18765) etkilenmez.

## Kurulum

PowerShell'de, repo klasöründe:

1. `.\pilot\Start-PacRise.ps1`: Motoru başlatır. Pacifica'yı tarama için `NB_EXTRA_PERP_DEXES=Pacifica` anahtarıyla açar.
2. Panel `http://127.0.0.1:18766` yanıt verince **bir kez** `.\pilot\Configure-PacRise.ps1` çalıştırılır. Bu komut:
   - RISEx taker ücretini %0,03 olarak yazar. Bu değer sahibin ana motora kendi girdiği değerdir (`pilot/pilot_api.py`, `LIVE_USER_FEES`); RISEx belgesiyle doğrulanmadı.
   - Pacifica için giriş yapmaz. Motorun kullandığı CCXT tarifesi (taker %0,04) public tarifeyle aynıdır: `api.pacifica.fi/api/v1/info/fees`, seviye 0, okunma tarihi 21.12.2026.
   - Yeni bir paper dönemi başlatır: yalnızca Pacifica + RISEx, borsa başı 1.000 $ ayrı teminat, funding + fiyat yakınsaması stratejileri.

   Komut yeni dönem başlattığı için tekrar çalıştırılırsa mevcut dönem arşivlenir.

Hesabındaki RISEx ücreti farklıysa: ücreti panel → Ayarlar → "Borsa taker ücretleri" alanından **Configure'dan önce** değiştir, ya da `LIVE_USER_FEES` değerini güncelle.

## İzleme

- `.\pilot\Status-PacRise.ps1`: Süreç, panel, ağ korumasının reddettiği istekler ve disk kullanımı.
- `.\pilot\Report-PacRise.ps1`: Adaylar, elenme nedenleri ve pozisyonları `reports\` klasörüne JSON olarak yazar.
- Panel → Çoklu paper: dönem raporu (30 gün, stres, kazanç/kayıp oranı vb.).
- `.\pilot\Stop-PacRise.ps1`: Yalnızca bu testi durdurur. Veritabanı yerinde kalır.

## Beklenenler

- **İlk saatlerde işlem açılmaz.** Funding kanıt kapıları her bacakta en az 6 gerçekleşmiş ödeme, 3 yayımlanan/gerçekleşen oran karşılaştırması ve doğrulanmış işaret ister. 7 günlük geçmiş de tamamlanmalıdır. Bu birikene kadar adaylar "kanıt yetersiz" nedeniyle elenir.
- **Kâr garanti değildir.** 21.12.2026 tarihli tek ölçümde, son 7 günün gerçekleşen funding farkıyla en iyi çiftler, 4 taker ücreti ve defter maliyetini yaklaşık 2–7 günde karşılıyordu. Funding farkı dönebilir.

## Doğrulama (21.12.2026)

Bulut ortamında, yalnızca test düzeneğiyle denendi (repo dışında bir proxy uyarlaması kullanıldı; Windows'ta gerekmez):
- Motor açıldı. Pacifica tarama listesinde göründü.
- Pacifica ve RISEx seçilebilir oldu ve çalışma alanı kuruldu.
- 44 piyasa bulundu, 11 ortak varlık eşleşti, funding ve yakınsama adayları sıralandı.
- Girişler, tasarlandığı gibi, funding kanıtı birikene kadar kapalı kaldı.
- 30 günlük çalıştırma yapılmadı.

## Bilinen eksikler

- **Eşleşmeyen varlıklar:** 7 günlük analizde öne çıkan XMR, TAO, STRK ve ZRO bu masada henüz eşleşmiyor. `NB_UNIVERSE_MIN_USD` 250.000 $'a indirilince yalnızca LIT eklendi. Neden henüz bulunmadı.
- **PopDEX:** Dahil değil. Adaptörü yok; API belgesi ve erişim gerekiyor.
- **Emir tipi:** Maker emir simülasyonu yok. Dört bacak da taker sayılır.
