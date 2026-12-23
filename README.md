# trace-mini — yerel OTLP trace aracı

trace-mini, gerçek OpenTelemetry trace span’lerini alıp yerel SQLite veritabanında saklayan bir trace explorer’dır. Web arayüzündeki servis haritası, hata/yavaş trace filtreleri, latency yüzdelikleri ve waterfall görünümü saklanan trace’lerden hesaplanır. Sayfa veriyi her 5 saniyede API’den yeniler.

## Ekran görüntüleri

**Servis özeti:** İstek yoğunluğu, gecikme yüzdelikleri, hata oranı, servis haritası, son trace’ler ve seçili trace’in waterfall görünümü tek ekranda.

![trace-mini servis özeti ve trace paneli](trace-mini-preview.png)

**Hata inceleme:** Hata filtresiyle seçilen trace’in waterfall’ı ve seçili span’ın durum, attribute ve event ayrıntıları.

![Hata filtresi ve span ayrıntıları](trace-mini-error-details.png)

> Görüntülerdeki veriler örnek göndericiyle üretilmiş **sentetik test verileridir**; uygulama gerçek OTLP trace’leri de kabul eder. Boş bir kurulumda örnekler otomatik eklenmez.

## Nasıl çalışır?

1. OpenTelemetry ile izlenen uygulama veya Collector, span’leri OTLP/HTTP ya da OTLP/gRPC ile gönderir.
2. Yerel Python sunucusu trace’leri alır ve SQLite’a kaydeder.
3. Dashboard, yerel JSON API üzerinden verileri okuyup servis ilişkilerini, filtreleri, grafikleri ve waterfall’ı günceller.

```text
Uygulama / OpenTelemetry Collector
      │ OTLP/HTTP :4318 veya OTLP/gRPC :4317
      ▼
trace-mini receiver → SQLite → yerel API → Dashboard :8080
```

İçerikteki örnek gönderici gerçek bir OTLP isteği gönderir; ayrı bir uygulama bağlamadan tüm veri yolunu denemek için kullanılabilir. OTLP Metrics veya Logs alıcısı değildir; gösterilen sayılar trace verisinden türetilir.

## Hızlı başlatma

Python 3.10+ ile proje klasöründe:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python server.py
```

Arayüz: [http://127.0.0.1:8080](http://127.0.0.1:8080)<br>
Sağlık kontrolü: [http://127.0.0.1:8080/healthz](http://127.0.0.1:8080/healthz)

Windows’ta Python 3.10+ yüklüyse proje klasöründeki `start.bat` dosyasına çift tıkla. İlk çalıştırmada sanal ortamı oluşturup bağımlılıkları kurar; sonraki başlatmalarda yerel servisi açar. Servis açık kaldığı sürece siyah konsol penceresini kapatma; arayüzü tarayıcıda `http://127.0.0.1:8080` adresinde kullan. Kapatmak için konsolda `Ctrl+C` tuşla. İlk kurulumda Python paketlerini indirmek için internet bağlantısı gerekir.

Yerel receiver’lar varsayılan olarak yalnızca `127.0.0.1` üzerinde dinler:

- OTLP/HTTP traces: `http://127.0.0.1:4318/v1/traces` — OTLP JSON veya Protobuf, gzip içeriği de kabul edilir.
- OTLP/gRPC traces: `127.0.0.1:4317` — standart `opentelemetry.proto.collector.trace.v1.TraceService/Export` servisi.

## Uygulamanı bağla

OpenTelemetry SDK’sı bulunan uygulamada OTLP exporter’ını etkinleştir. OTLP/HTTP örneği:

```bash
export OTEL_SERVICE_NAME=checkout-api
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:4318/v1/traces
```

OTLP/gRPC için:

```bash
export OTEL_SERVICE_NAME=checkout-api
export OTEL_EXPORTER_OTLP_PROTOCOL=grpc
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4317
```

SDK ve exporter paketlerini uygulamanın kendi diline göre ekleyip trace üretimini etkinleştir. `service.name` resource niteliği, servis haritasında ve servis filtrelerinde kullanılır. Trace’lerin görünmesi için en az bir SDK/exporter’ın bu receiver’a veri göndermesi gerekir.

İsteğe bağlı olarak alıcıyı elle denemek için, **sentetik örnek trace** gönderen aracı çalıştırabilirsin:

```bash
python examples/send_example_traces.py --count 8
```

Bu komut 8 yapay trace ve 16 span ekler; varsayılan olarak otomatik çalışmaz. Gerçek uygulama verisiyle karışmaması için yalnızca alım hattını denemek istediğinde kullan.

Windows’ta `start.bat` çalışır durumdayken ayrı bir komut penceresinde proje klasörüne geçip şu komutu kullanabilirsin:

```bat
.venv\Scripts\python.exe examples\send_example_traces.py --count 8
```

## Arayüzde neler var

- Trace throughput, p50/p95/p99 süreleri, hata oranı ve aktif servis sayısı
- Span parent/child ilişkilerinden türetilen servis haritası
- Trace ID, span adı ve servis üzerinde arama; servis, hata ve yavaşlık filtreleri
- Trace seçimine göre zaman ölçekli span waterfall’ı; seçili span’ın attribute/event/link ayrıntıları
- Görünen trace özetlerini JSON olarak dışa aktarma

Trace listesi seçili zaman aralığındaki en yeni 12 eşleşmeyi gösterir. “Slow” eşiği varsayılan olarak 500 ms’dir.

## Yerel Docker Compose

Docker kuruluysa proje klasöründe:

```bash
docker compose up --build
```

UI ve OTLP portları host üzerinde yalnızca loopback’e bağlanır (`127.0.0.1:8080`, `:4317`, `:4318`). SQLite dosyası kalıcı `trace-mini-data` volume’unda tutulur. Durdurmak için `Ctrl+C`, arka plandaki servisi kapatmak için `docker compose down` kullan. Veritabanını da bilerek silmek istersen `docker compose down -v` komutu volume’u kaldırır.

## Veri ve sinyal kapsamı

- SQLite dosyası varsayılan olarak `data/trace-mini.sqlite3` konumunda oluşturulur; `TRACE_DB_PATH` ile değiştirilebilir.
- Span kimlikleri, ebeveyn ilişkileri, servis/resource ve instrumentation scope bilgileri, attribute’lar, event’ler, link’ler, zamanlar ve durum veritabanında saklanır.
- Eski trace’ler varsayılan olarak 30 gün sonra temizlenir. `RETENTION_DAYS` süresini değiştir; `0` otomatik temizliği kapatır.
- Bu sürüm OTLP’nin **traces** sinyalini alır. Ekrandaki throughput, latency ve hata metrikleri gelen trace’lerden türetilir; OTLP Metrics ve OTLP Logs sinyalleri alınmaz.

## Yapılandırma

| Ortam değişkeni | Varsayılan | Açıklama |
|---|---:|---|
| `APP_HOST` / `APP_PORT` | `127.0.0.1` / `8080` | UI ve JSON API dinleme adresi/portu |
| `OTLP_HOST` | `127.0.0.1` | OTLP HTTP ve gRPC receiver dinleme adresi |
| `OTLP_HTTP_PORT` | `4318` | OTLP/HTTP portu |
| `OTLP_GRPC_PORT` | `4317` | OTLP/gRPC portu |
| `TRACE_DB_PATH` | `data/trace-mini.sqlite3` | SQLite veritabanı dosyası |
| `SLOW_TRACE_MS` | `500` | “Slow” trace eşiği (ms) |
| `RETENTION_DAYS` | `30` | Saklama süresi; `0` temizliği devre dışı bırakır |
| `ACCESS_LOG` | `0` | HTTP access loglarını açmak için `1` |

## Testler

```bash
python -m unittest discover -s tests -v
```

Testler OTLP/HTTP JSON ve Protobuf, OTLP/gRPC, trace arama/servis ilişkileri, hatalı trace ID reddi ve retention temizliğini geçici SQLite dosyalarıyla doğrular. Uçtan uca test, gerçek `server.py` sürecini geçici portlarda başlatır; örnek trace üreticisini OTLP/HTTP ile, bir test trace’ini OTLP/gRPC ile çalıştırır ve sağlık, SQLite kayıtları, dashboard API, arama, hata/yavaş filtreleri ve servis ilişkilerini denetler. Docker Compose yapılandırması isteğe bağlıdır; Python ile çalıştırmak için Docker gerekmez.

## Güvenlik notu

OTLP receiver’ları ve UI bu yerel sürümde kimlik doğrulama veya TLS sunmaz. Varsayılan olarak loopback’te dinler; Compose portlarını da yalnızca loopback’e açar. Başka bilgisayarlardan erişim gerekiyorsa portları internete doğrudan açma; güvenilir özel ağ ve TLS/kimlik doğrulamalı bir proxy arkasında kullan. Telemetri attribute’ları hassas değerler içerebilir; SQLite dosyası yerel veridir ve yedekleme/erişim politikası kurulum sahibinin kontrolündedir.
