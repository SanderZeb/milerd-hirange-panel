# Milerd HiRange – panel

Panel w przeglądarce dla miernika [Milerd HiRange](https://www.milerd.pl/produkty/milerd-hirange/): 6 wykresów na żywo, zapis ciągły, oznaczanie zdarzeń, eksport CSV.

**Model:** Milerd HiRange, firmware 1.1.0. Na ekranie informacyjnym miernika: `MLRD:290.3`, `PROG:1.1.0`. Z innym urządzeniem lub inną wersją firmware panel nie uruchomi odczytu.

## Uruchomienie

Potrzebne: [uv](https://docs.astral.sh/uv/), włączony miernik i kabel USB do transmisji danych. Sprawdzone na macOS.

```bash
git clone https://github.com/SanderZeb/milerd-hirange-panel.git
cd milerd-hirange-panel
uv run panel.py          # http://127.0.0.1:8765
uv run panel.py --demo   # dane symulowane, bez miernika
```

Pomiary zostają na komputerze, w pliku `hirange.db`: pełne odczyty przez 7 dni, minutowe minimum, średnia i maksimum na stałe. Program tylko czyta z miernika, niczego w nim nie zmienia.

Kolejność kanałów ustalono na podstawie danych. Nie porównano jej jeszcze z ekranem miernika.

## Testy

```bash
uv run --no-project --with pyserial python -m unittest test_panel
```

## Źródła

Ramki protokołu i wzór dla radia: [kkettinger/milerd-hirange-cli](https://github.com/kkettinger/milerd-hirange-cli), licencja MIT w [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Licencja

[MIT](LICENSE)
