# Borsalar arası fonlama + fiyat farkı (PAPER)

RISEx, Lighter, QFEX, Hyperliquid (hisse/emtia pazarı xyz dahil), TxFlow, Variational ve Extended'ı dakikada bir okur. Bir borsada **sahte** alış, diğerinde aynı miktarda **sahte** satış açar. Gerçek emir gönderemez; hesap ve anahtar istemez.

## Bilgisayarda
- `Borsa-Fark-Baslat.cmd`: başlatır, pencere açık kalmalı. `Borsa-Fark-Durum.cmd`: sonucu gösterir.
- Python 3.10+ gerekir. Pencere kapatılırsa 2 dakika sonra tekrar başlat; kaldığı yerden devam eder.

## Sunucuda (7/24)
Ubuntu 22.04 veya 24.04, 1 işlemci, 2 GB RAM, 20 GB disk yeter. Sunucuya bağlanınca (`ssh root@SUNUCU_IP`):

```bash
curl -fsSL https://raw.githubusercontent.com/0xdefimaster/neutralbasis/claude/ecstatic-albattani-uvwjdv/sunucu-kur.sh -o sunucu-kur.sh
```
```bash
bash sunucu-kur.sh
```
Sonuç: `fark`. Canlı akış: `fark izle`. Güncelleme: `bash sunucu-kur.sh` yeniden. Sunucu yeniden başlarsa program kendiliğinden açılır. Dışarıya port açmaz.

## İki işlem türü, tek sanal cüzdan
**Fiyat farkı (GAP):** fark, o borsa çiftinin kendi kaydındaki normal seviyeden olağan oynamanın 3 katı kadar çıkarsa. Fonlama yalnızca giderse hesaba girer (24 saatlik). Çıkış: fark normale dönünce kârda, 40 baz puan zararda, 24 saatte ya da ödenen fonlama beklenen kârı aşınca.

**Fonlama (FUNDING):** satılan borsa, alınan borsadan fazla ödüyorsa. Şartlar:
- son 24 saatte en az 12 saatlik kayıt ve saatlerin en az %80'inde aynı yön,
- hesapta bugünkü oranla 24 saatlik ortancanın **düşük olanı**, 72 saat için,
- bütün masraf **en geç 36 saatte** çıkmalı,
- giriş anındaki fiyat farkı da kâra/zarara eklenir.
Çıkış: fonlama yönü 2 saat ters kalınca, 80 baz puan zararda ya da 7 günde.

İkisinde de dört komisyon, iki makas ve kayma düşüldükten sonra **en az 10 baz puan** kalmalı.

## Diğer kurallar
- **Öğrenme:** her çift için en az 120 kayıt ve 6 saat; fonlama için 12 saat.
- **Aynı ürün mü:** endeksler 25 baz puandan fazla ayrışırsa elenir. (2026-12-24'te QNT, PURR, ZETA ve TSMC aynı adla farklı ürünlerdi.)
- **Variational:** fiyatlarını dakikada bir toplu yayımlıyor, her biri 4-63 saniye eski (2026-12-24 ölçümü). Yalnızca diğer borsanın o ana 15 saniyeden yakın kaydıyla karşılaştırılır; sahte dolum karardan sonra üretilmiş kotasyonu bekler. Petrol, gaz ve bakır alınmaz: vade ayı yayımlanmıyor.
- **Extended:** yalnızca gerçek emir defteri olan pazarlar; RFQ pazarlarının defteri göstergedir, alınmaz.
- **Hisse, endeks, emtia:** yeni işlem yalnızca QFEX takvimine göre seans açıkken.
- **Varlıklar:** günde bir seçilen 50 ürün; 35'i hacme, 15'i fonlama farkına göre.

## Para
Toplam 1.000 $ sanal bakiye, 7 borsaya eşit (~143 $). Bacak başına 200 $, 2x, en çok 3 açık pozisyon (en çok 2'si fonlama). Borsalar arası aktarım yapılmaz. Toplam zarar %5 olunca yeni giriş durur. Ayarlar değişirse yeni dönem başlar; eski sonuç dosyada saklanır.

## Taker ücretleri (en düşük kademe, 2026-12-24)
| Borsa | Ücret | Kaynak |
|---|---|---|
| Lighter | %0 | docs.lighter.xyz, Standard hesap |
| Variational | %0 (maliyet kotasyonun içinde) | docs.variational.io |
| RISEx | %0,03 | **DOĞRULANMADI**: üçüncü taraf sayfalar; resmi sayfa okunamadı |
| Extended | kripto %0,035; diğerleri %0,015 | docs.extended.exchange, kademe 1 |
| Hyperliquid kripto | %0,045 | kademe 0 |
| Hyperliquid hisse/emtia (xyz) | piyasaya göre; büyüme modunda %0,009 | canlı `deployerFeeScale` ve `growthMode` |
| TxFlow | %0,045 | docs.txflow.com/trade/fees, VIP 0 |
| QFEX | hisse %0,10; endeks ve emtia %0,05 | docs.qfex.com/qfex/fees, kademe 5 |

## Bilinmeyenler
- Dakikada bir okunur; saniyeler süren farklar görünmez.
- İki bacağın gerçekten dolacağı varsayılır. Variational fiyatı göstergedir; gerçek kotasyon emir anında oluşur.
- Variational'ın en küçük miktar adımı public yanıtta yok (UNKNOWN; `/v1/instruments` ile doğrulanmalı).
- Fonlama, her borsanın ödeme aralığında yayımlanan son **tahmini** oranla işlenir; gerçekleşmiş ödeme değildir. RISEx'te artı oranı long tarafın ödediği varsayılır; belgesinde açık yazmıyor.
- Önceki PAPER pilotta (2026-11-10/12) 12 fonlama işleminin hiçbiri kâra geçmedi; masraf fonlamayı aştı. 36 saat şartı bunun için kondu, işe yarayacağı kanıtlanmadı.
- Para yatırma/çekme ve ağ masrafları hesapta yok.
- RISEx ve QFEX'in genel istek sınırı belgede bulunamadı.
- Testlerdeki bütün fiyatlar MOCK'tur ve kârlılık kanıtı değildir.
