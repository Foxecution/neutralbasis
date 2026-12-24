# Variational fiyat farkı masası (PAPER)

Aynı varlığın Variational'daki swap ve perp fiyatı arasındaki farkı izler. **Gerçek emir göndermez**, hesap ve anahtar istemez. Tek bir public adresi okur.

## Kullanım
1. `Fark-Baslat.cmd`: kaydı başlatır. Pencere açık kaldıkça dakikada bir okur. Tekrar başlatınca kaldığı yerden devam eder.
2. `Fark-Durum.cmd`: farkları, sanal bakiyeyi ve değerlendirme şartlarını gösterir.

Kayıt `data-gap/omni_gap.sqlite3` dosyasındadır. Ana motorun veritabanına dokunmaz.

## Çiftler
| Ad | Swap | Perp |
|---|---|---|
| USOIL | USOIL | CL |
| UKOIL | UKOIL | BZ |
| XAU | XAU | XAU |
| XAG | XAG | XAG |

US500 (biri endeks, diğeri ETF) ve bakır (vade ayları farklı) bilerek dışarıda.

## Kurallar
- **Önce öğrenir:** Her çift için en az 48 saat ve 500 kayıt olmadan işlem açmaz.
- **Vade kaymasını ayıklar:** Petrol swap endeksi her gün sonraki vadeye biraz kayar ve fark kendiliğinden büyür. Bu, yayımlanan günlük ödemeyle düzeltilir. Ham farka bakarak girilmez.
- **Giriş:** Fark normal seviyesinden sapmış olmalı ve makas, kayma, olası ödeme gideri düşüldükten sonra en az 10 baz puan kalmalı. Emir bir sonraki taze kotasyonda dolar; fark o ana kadar kapandıysa işlem iptal olur.
- **Fonlama strateji değildir:** Beklenen kazanca yazılmaz, gider olacaksa düşülür. Açık pozisyonda yayımlanan ödemeler yine de hesaba işlenir.
- **Çıkış:** fark normale dönünce, 60 baz puan zararda, 5 günde, cuma 15:00 New York saatinde ya da CL/BZ vade geçişinde.
- **Para:** 1.000 $ sanal bakiye, bacak başına 800 $, 2x, tek pozisyon. Toplam zarar %5 olunca yeni giriş durur.
- **CL/BZ vade geçişi:** Her ayın 4-11. iş günlerinde petrol çiftlerinde işlem yoktur, geçmiş baştan öğrenilir.

## Bilinmeyenler
- Public fiyatlar **gösterge niteliğindedir**; gerçek kotasyon ancak emir anında oluşur. İki bacağın gerçekten aynı anda dolup dolmayacağı ölçülmedi.
- Kotasyonlar yaklaşık 70 saniyede bir yenileniyor (2026-12-24 ölçümü). Daha kısa süren farklar görünmez.
- Borsa tatilleri bilinmiyor. Swap fiyatı 15 dakika hiç değişmezse piyasa kapalı sayılır.
- Yayımlanan oran, gerçekleşmiş ödeme kanıtı değildir. Görülmeyen ödeme uydurulmaz, işlem işaretlenir.
- Testlerdeki bütün fiyatlar MOCK'tur ve kârlılık kanıtı değildir.

## Gerçek para
Bu masa gerçek işlem açamaz ve açacak bir ayarı yoktur. Rapordaki şartlar sağlanmadan sonuç karar için yeterli değildir.
