# Borsalar arası fiyat farkı (PAPER)

RISEx, Lighter, QFEX, Hyperliquid (hisse/emtia pazarı xyz dahil) ve TxFlow'un emir defterlerini dakikada bir okur. Fark anormal olunca ucuz borsada **sahte** alış, pahalı borsada **sahte** satış açar. Gerçek emir gönderemez; hesap ve anahtar istemez.

## Kullanım
- `Borsa-Fark-Baslat.cmd`: başlatır. Pencere açık kalmalı. Kapanırsa 2 dakika sonra tekrar başlat; kaldığı yerden devam eder.
- `Borsa-Fark-Durum.cmd`: sonucu gösterir.

Kayıt: `data-gap/cross_gap.sqlite3`. Ana motorun veritabanına dokunmaz.

## Ne zaman işlem açar
1. **Normali öğrenir:** her borsa çifti için en az 240 kayıt ve 6 saat. Kalıcı bir fark fırsat sayılmaz.
2. **Aynı ürün mü bakar:** iki borsanın endeksi 25 baz puandan fazla ayrışıyorsa elenir. 2026-12-24'te QNT, PURR, ZETA ve TSMC'nin aynı adla farklı ürünler olduğu görüldü.
3. **Zararı baştan hesaplar:** farktan şunlar düşülür:
   - iki borsada giriş ve çıkış komisyonu (4 işlem),
   - iki defterin gerçek makası, bacak büyüklüğündeki ortalama dolum fiyatıyla,
   - kayma payı,
   - **24 saatlik tahmini fonlama gideri**. Fonlama geliri olacaksa kazanca yazılmaz.
4. Kalan **en az 10 baz puan** ise ve sapma olağan oynamanın 3 katıysa defterleri yeniden okur. Fırsat hâlâ duruyorsa işlem açılır.
5. Hisse, endeks ve emtiada yalnızca QFEX'in yayımladığı takvime göre seans açıkken yeni işlem açar (tatiller dahil).

## Ne zaman kapatır
Fark normale dönüp işlem kârdayken; 40 baz puan zararda; ödenen fonlama beklenen kârı aşınca; 24 saatte; ya da bir bacağın teminatı bitince (tasfiye).

## Para
Borsa başına 200 $, toplam 1.000 $ sanal bakiye. Bacak başına 300 $, 2x, en çok 2 açık pozisyon. Borsalar arası para aktarımı yapılmaz. Toplam zarar %5 olunca yeni giriş durur.

## Kullanılan taker ücretleri (en düşük kademe, 2026-12-24)
| Borsa | Ücret | Kaynak |
|---|---|---|
| Lighter | %0 | docs.lighter.xyz, Standard hesap |
| RISEx | %0,03 | **DOĞRULANMADI**: üçüncü taraf sayfalar; resmi sayfa okunamadı |
| Hyperliquid kripto | %0,045 | kademe 0 |
| Hyperliquid hisse/emtia (xyz) | piyasaya göre; büyüme modunda %0,009 | canlı `deployerFeeScale` ve `growthMode` |
| TxFlow | %0,045 | docs.txflow.com/trade/fees, VIP 0 |
| QFEX | hisse %0,10; endeks ve emtia %0,05 | docs.qfex.com/qfex/fees, kademe 5 |

## Bilinmeyenler
- Dakikada bir okunur; saniyeler süren farklar görünmez.
- İki bacağın gerçekten aynı anda dolacağı varsayılır. Gerçekte biri dolmayabilir.
- Fonlama her saat başı, yayımlanan son **tahmini** oranla işlenir; gerçekleşmiş ödeme değildir. RISEx ve QFEX'te artı oranı long tarafın ödediği varsayılır; RISEx belgesinde açık yazmıyor.
- Para yatırma/çekme ve ağ masrafları hesapta yok.
- RISEx ve QFEX'in genel istek sınırı belgede bulunamadı.
- Testlerdeki bütün fiyatlar MOCK'tur ve kârlılık kanıtı değildir.
