# Borsalar arası fonlama + fiyat farkı (PAPER)

Extended, Lighter, Variational, RISEx ve QFEX. **En az 2 borsada olan bütün ürünler** izlenir (2026-12-24'te 220 ürün, ~400 borsa çifti) ve çiftlere 2 saniyede bir bakılır. Bir borsada **sahte** alış, diğerinde aynı miktarda **sahte** satış açar. Gerçek emir gönderemez; hesap ve anahtar istemez.

## Bilgisayarda
- `Borsa-Fark-Baslat.cmd`: başlatır, pencere açık kalmalı. `Borsa-Fark-Durum.cmd`: sonucu gösterir.
- Python 3.10+ gerekir. Pencere kapatılırsa 2 dakika sonra tekrar başlat; kaldığı yerden devam eder.

## Sunucuda (7/24)
Ubuntu 22.04 veya 24.04, 1 işlemci, 2 GB RAM, 20 GB disk yeter. Canlı akış ayda ~1 TB indirir; aylık trafik hakkı bunun üstünde olmalı. Sunucuya bağlanınca (`ssh root@SUNUCU_IP`):

```bash
curl -fsSL https://raw.githubusercontent.com/0xdefimaster/neutralbasis/claude/ecstatic-albattani-uvwjdv/sunucu-kur.sh -o sunucu-kur.sh
```
```bash
bash sunucu-kur.sh
```
Sonuç: `fark`. Canlı akış: `fark izle`. Güncelleme: `bash sunucu-kur.sh` yeniden. Sunucu yeniden başlarsa program kendiliğinden açılır. Dışarıya port açmaz.

## İki işlem türü, tek sanal cüzdan
**Fiyat farkı (GAP):** fark, o borsa çiftinin kendi kaydındaki normal seviyeden olağan oynamanın 3 katı kadar çıkarsa. Fonlama yalnızca giderse hesaba girer (24 saatlik). Çıkış: fark normale dönünce kârda, 40 baz puan zararda, tasfiyeye yaklaşınca, 24 saatte ya da ödenen fonlama beklenen kârı aşınca.

**Fonlama (FUNDING):** satılan borsa, alınan borsadan fazla ödüyorsa. Şartlar:
- son 24 saatte en az 12 saatlik kayıt ve saatlerin en az %80'inde aynı yön,
- hesapta bugünkü oranla 24 saatlik ortancanın **düşük olanı**, 72 saat için,
- bütün masraf **en geç 36 saatte** çıkmalı,
- giriş anındaki fiyat farkı da kâra/zarara eklenir.
Çıkış: fonlama yönü 2 saat ters kalınca, 80 baz puan zararda, tasfiyeye yaklaşınca ya da 7 günde.

Dört komisyon, iki makas ve kayma düşüldükten sonra fiyat farkında en az **5**, fonlamada en az **10 baz puan** kalmalı.

## Fiyat nasıl okunuyor
- **Extended, Lighter, RISEx, QFEX:** canlı akış (en iyi alış/satış). Akış koparsa o borsanın bütün fiyatları silinir; eski fiyatla işlem yapılmaz.
- **Sahte işlemden önce** iki borsanın tam defteri yeniden okunur, her miktarın gerçek maliyeti hesaplanır ve bütün şartlar bir daha sınanır. Kaybolan farklar raporda ayrıca sayılır.
- **Extended'ın tam defteri bayat:** herkese açık defter dakikada bir yenileniyor (2026-12-24 ölçümü: 57 saniyeye kadar eski, 5-17 baz puan sapma). Fiyat yalnızca canlı akıştan alınır; defterden yalnızca miktarın maliyeti hesaplanır. RFQ pazarlarının defteri göstergedir, alınmaz.
- **Variational:** fiyatlarını dakikada bir toplu yayımlıyor, her biri 4-63 saniye eski. Diğer borsanın **o andaki** fiyatıyla karşılaştırılır; sahte dolum bir sonraki kotasyonu bekler. Petrol, gaz ve bakır alınmaz: vade ayı yayımlanmıyor.

## Emir gecikmesi ve tek bacak
- Karar verildikten sonra **1 saniye** beklenir, fiyatlar yeniden okunur ve sahte dolum o geç fiyattan yazılır (okuma süresiyle birlikte gerçekte 1,4-1,9 saniye ölçüldü). 1 saniye bir varsayımdır.
- **Giriş:** bir bacak, karar fiyatından en çok 2,5 baz puan kötüyse dolar. İkisi de kaçtıysa işlem açılmaz. Yalnız biri dolduysa o bacak 1 saniye sonraki fiyattan kapatılır ve sonucu `ONE_LEG` olarak hesaba yazılır.
- **Çıkış:** sınır yoktur, geç fiyat ne ise o. Defter okunamazsa yeniden denenir.
- **Variational:** kotasyonu dakikada bir yayımlandığı için 1 saniyelik değişimi ölçülemez. Önce diğer borsanın bacağı denenir, sonra Variational kotasyonu değişmemiş sayılır; o kotasyonun gerçekte duruyor olacağı UNKNOWN.
- Elenen farkın nedeni kaydedilir: fark mı kapandı, miktarın masrafı mı yedi.

## Diğer kurallar
- **Öğrenme:** her çift için en az 100 kayıt ve 6 saat; fonlama için 12 saat.
- **Aynı ürün mü:** endeksler 25 baz puandan fazla ayrışırsa elenir (Variational endeks yayımlamadığı için mark fiyatıyla, 200 baz puan).
- **Hisse, endeks, emtia:** yeni işlem yalnızca QFEX takvimine göre seans açıkken; QFEX'te olmayan ABD hisselerinde AAPL'nin saatleri geçerli. Kore/Çin hisseleri, döviz ve henüz sınıfı belirsiz ürünler yalnızca izlenir.

## Para
Borsa başına 250 $, toplam 1.250 $ sanal bakiye. Bacak başına **200 $ teminat**; bir borsanın 250 $'ı tek bacağa yettiği için en çok 2 açık pozisyon (en çok 1'i fonlama). Borsalar arası aktarım yapılmaz. Toplam zarar %5 olunca yeni giriş durur. Ayarlar değişirse yeni dönem başlar; eski sonuç dosyada saklanır.

**Kaldıraç coine göre:** en çok 5x; iki borsadan biri daha azına izin veriyorsa o kullanılır (3x → 600 $'lık bacak). Variational sınırını yayımlamadığı için orada diğer borsanın sınırı geçerlidir.

**Miktar deftere göre:** 1.000, 800, 600, 400 ve 200 $ ayrı ayrı hesaplanır, masraflardan sonra **dolar olarak en çok kazandıran** seçilir. Bir işlem en az 0,20 $ beklenen kâr ister.

**Tasfiye:** Lighter'da sürdürme teminatı, pazarın başlangıç teminatının %60'ı (2026-12-24 yanıtından); diğer borsalarda da aynı oran **varsayılır**, en az %5. En yüksek kaldıracı 5x olan bir coinde bu, yaklaşık %8 ters harekette tasfiye demektir. Bir bacak bu payın %75'ini kaybedince iki bacak birden kapatılır (`LIQ_NEAR`). Yine de tasfiye olursa teminatın tamamı silinir.

## Taker ücretleri (en düşük kademe, 2026-12-24)
| Borsa | Ücret | Kaynak |
|---|---|---|
| Lighter | %0 | docs.lighter.xyz, Standard hesap |
| Variational | %0 (maliyet kotasyonun içinde) | docs.variational.io |
| RISEx | %0,03 | **DOĞRULANMADI**: üçüncü taraf sayfalar; resmi `/v1/user/fees` yanıtı hesap girişi istiyor |
| Extended | kripto %0,035; diğerleri %0,015 | docs.extended.exchange, kademe 1 |
| QFEX | hisse %0,10; endeks ve emtia %0,05 | docs.qfex.com/qfex/fees, kademe 5 |

## Bilinmeyenler
- Kısmi dolum, borsanın emri reddetmesi ve bakım durumu denenmiyor. Çıkışta iki bacağın birlikte dolduğu varsayılır. Variational fiyatı göstergedir; gerçek kotasyon emir anında oluşur.
- Variational'ın en küçük miktar adımı ve pazar başına en yüksek kaldıracı public yanıtta yok (UNKNOWN; `/v1/instruments` ile doğrulanmalı).
- Fonlama, her borsanın ödeme aralığında yayımlanan son **tahmini** oranla işlenir; gerçekleşmiş ödeme değildir. RISEx'te artı oranı long tarafın ödediği varsayılır; belgesinde açık yazmıyor.
- Önceki PAPER pilotta (2026-11-10/12) 12 fonlama işleminin hiçbiri kâra geçmedi; masraf fonlamayı aştı. 36 saat şartı bunun için kondu, işe yarayacağı kanıtlanmadı.
- Aynı pilottaki 3 fiyat farkı işlemi (+2,00 $) Extended'ın tam defterinden okunan fiyatlarla yapılmıştı. O defter bugün bayat; o gün de öyleyse kârın bir kısmı hayali olabilir. O günün defterleri olmadığı için UNKNOWN.
- Para yatırma/çekme ve ağ masrafları hesapta yok.
- Testlerdeki bütün fiyatlar MOCK'tur ve kârlılık kanıtı değildir.
