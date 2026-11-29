Polska [ortofotomapa](https://www.geoportal.gov.pl/pl/dane/ortofotomapa-orto/) jako usługa kafelków rastrowych XYZ.

Przydatne jako warstwa podkładowa w mapach internetowych.

Projekt w fazie testów, żeby sprawdzić czy to podejście w ogóle będzie działać.

## Ustawienia

Ustawienia są odczytywane ze zmiennych środowiskowych z prefiksem `ORTOPOL_` oraz z pliku `.env` w katalogu, z którego uruchamiana jest aplikacja. Zmienne środowiskowe mają pierwszeństwo przed plikiem `.env`, a flagi wiersza poleceń (np. `ortopol serve --port 9000`) przed jednym i drugim.

| Zmienna             | Domyślnie   | Opis                                                  |
|---------------------|-------------|-------------------------------------------------------|
| `ORTOPOL_HOST`      | `127.0.0.1` | adres, na którym nasłuchuje serwer                    |
| `ORTOPOL_PORT`      | `8000`      | port serwera                                          |
| `ORTOPOL_LOG_LEVEL` | `info`      | poziom logowania serwera (np. `debug`, `info`, `warning`) |

Przykładowy plik `.env`:

```dotenv
ORTOPOL_HOST=0.0.0.0
ORTOPOL_PORT=8080
```

Definicje ustawień znajdują się w [`src/ortopol/config.py`](src/ortopol/config.py).

## Testy

```sh
uv run pytest            # kolejno
uv run pytest -n auto    # równolegle, jeden proces na rdzeń
```

Testy korzystające z bazy łączą się z serwerem z `ORTOPOL_TEST_DATABASE_URL`, a gdy ta zmienna nie jest ustawiona, z `ORTOPOL_DATABASE_URL`. W devcontainerze to usługa `db-test`: PostGIS z danymi w pamięci i wyłączonym fsync, więc testy nie dotykają bazy deweloperskiej ani dysku, a jej zawartość znika przy restarcie. Każdy test dostaje własną bazę, sklonowaną z szablonu z PostGIS (szczegóły w [`tests/conftest.py`](tests/conftest.py)).

## Narzędzia

Skrypty w [`tools/`](tools/) są samodzielne ([PEP 723](https://peps.python.org/pep-0723/)): `uv run` instaluje ich zależności sam, bez pakietu `ortopol`, więc działają z każdej maszyny, która dosięga bazy.

[`tools/queue_tui.py`](tools/queue_tui.py) to podgląd kolejki i workerów w terminalu, odświeżany co kilka sekund: liczby arkuszy według statusu (w tym czekające na ponowienie i osierocone `running`), przepustowość z ostatnich 15 minut i godziny z prognozą końca, lista workerów z fazą, postępem i wiekiem heartbeatu, ostatnie próby oraz błędy pogrupowane według treści.

```sh
uv run tools/queue_tui.py
uv run tools/queue_tui.py --dsn postgresql://… --interval 10
```

Adres bazy pochodzi z `--dsn`, potem z `ORTOPOL_DATABASE_URL` w pliku podanym przez `--env-file` (wygrywa ze środowiskiem, więc z devcontainera można wskazać inną bazę), potem ze zmiennej środowiskowej, potem z `.env`. Podgląd produkcji przez tunel SSH: `cloud/monitor_workers.sh` (czyta `cloud/monitor.env`). Sesja jest tylko do odczytu, więc skrypt można kierować na produkcję i uruchamiać z rolą mającą wyłącznie `SELECT`. Klawisze: `q` wyjście, `r` odśwież, `p` pauza, `+`/`-` interwał.
