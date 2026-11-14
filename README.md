# NeutralBasis V3

NeutralBasis, perpetual piyasalarda funding farkını ve fiyat yakınsamasını araştıran bir Python uygulamasıdır. Gerçek kamuya açık piyasa verisini kullanır. Emirler, dolumlar, ücretler, funding muhasebesi ve PnL PAPER simülasyonu olarak hesaplanır.

Bu geliştirme dalı `v3/pricegap` adını taşır. V2 veri toplama, fırsat değerlendirme, paper muhasebe ve Control Center bileşenlerinin üzerine Price GAP araştırması ve L2 kayıt altyapısı ekler.

## Mevcut kapsam

| Bileşen | Durum |
|---|---|
| Funding ve yakınsama değerlendirmesi | V2 motoru ve kayıtlı veri araçlarında mevcut |
| Paper muhasebe ve replay | Simüle dolumlar, ücretler, funding ve bacak kurtarma kayıtları mevcut |
| Price GAP grid | Çevrimdışı araştırma modülü, motor girişine bağlanması bekliyor |
| L2 kayıt ve replay | Snapshot/delta, sıra sürekliliği, yeniden bağlantı, veri bütünlüğü ve kaynak doğrulama kontrolleri mevcut |
| Hyperliquid ve Lighter Core/RH L2 adaptörleri | Sahte bağlantılarla çevrimdışı test ediliyor, canlı bağlantı doğrulaması bekliyor |
| Yedekleme aracı | Git bundle, SQLite/WAL kopyası, hash doğrulama ve geri yükleme testi mevcut |

Grid performansı için yeterli eşzamanlı emir defteri geçmişi henüz bulunmuyor. Çevrimdışı test sonuçları, canlı piyasa koşullarındaki kârlılık ve uzun süreli operasyon için ayrıca doğrulama gerektirir.

## Windows kurulumu

Python 3.13 ve Git kullanılır. PowerShell içinde çalıştırın.

```powershell
git clone --branch v3/pricegap https://github.com/0xdefimaster/neutralbasis.git
cd neutralbasis
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B -m unittest discover -p "test_*.py"
```

Testler, veri setlerine veya işletim sistemi özelliklerine bağlı bazı kontrolleri atlayabilir. Sonuçtaki atlanan test sayısını ve gerekçelerini inceleyin. L2 adaptörleri ve yedekleme için odaklı kontrol aşağıdaki komutla yapılır.

```powershell
.\.venv\Scripts\python.exe -B -m unittest -v test_l2_adapters test_v3_backup
```

Control Center, kayıtlı verilerin görünümünü yerel tarayıcıya sunar.

```powershell
.\.venv\Scripts\python.exe -B -m tools.nb_control serve --build
```

Varsayılan adres `http://127.0.0.1:8765` olur. Verilerin konumu ve başka bilgisayara kurulum adımları [kurulum rehberinde](deploy/README.md) açıklanır. Bu dalı kurarken rehberdeki checkout adımında `v3/pricegap` kullanın.

## Veri ve yedekleme

Kayıtlı araştırma verilerinin konumu `NB_V2_BENCH_DIR`, çıktıların konumu `NB_V2_PAPER_DATA_DIR`, kapanış dışa aktarımı ise `NB_V2_CLOSES_FILE` ile belirlenir. Kaynak kod deposuyla birlikte büyük yerel veritabanları ve kişisel ayarlar dağıtılmaz.

Yedek planını görmek için aşağıdaki komutu kullanın.

```powershell
.\.venv\Scripts\python.exe -B -m tools.v3_backup plan
```

Git bundle commit edilmiş kaynakları içerir. `git status --short` çıktısındaki bekleyen değişiklikler için ayrıca koruma gerekir. Veritabanı yedeğinin kapsamı ve geri yükleme adımları [yedekleme planında](docs/v2/V3_BACKUP_PLAN.md) bulunur. Bir yedekleme testinin geçmesi, kullanıcının gerçek verilerinin yedeklendiği anlamına gelmez.

## Teknik belgeler

- [Price GAP grid ve replay kuralları](docs/v2/PRICEGAP_GRID.md)
- [L2 kaydedici, veri kaynağı ve bütünlük kontrolleri](docs/v2/PHASE_C_L2_RECORDER.md)
- [Pilot işlemlerinin adli incelemesi](docs/v2/PRICE_GAP_FORENSIC_AUDIT.md)
- [Funding ekonomisi incelemesi](docs/v2/FUNDING_ECONOMICS_REVIEW.md)
- [Hazırlık denetimi](docs/v2/53_PRODUCTION_READINESS_AUDIT.md)
- [Proje çalışma kuralları](CLAUDE.md)
