| config | wall s | done | dead | skip | retries | kills | coverage | wrong | caught | missed | false-ref | leaked | dups | tokens |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| clean-w1 | 15.014 | 290 | 0 | 0 | 0 | 0 | 72/72 | 0 | 0 | 0 | 0 | 0 | 0 | 48321 |
| clean-w4 | 3.94 | 290 | 0 | 0 | 0 | 0 | 72/72 | 0 | 0 | 0 | 0 | 0 | 0 | 48321 |
| faulty-w1 | 24.285 | 288 | 1 | 1 | 26 | 10 | 71/72 | 13 | 13 | 0 | 0 | 0 | 0 | 69436 |
| faulty-w4 | 8.978 | 288 | 1 | 1 | 17 | 5 | 71/72 | 12 | 12 | 0 | 0 | 0 | 0 | 66694 |

- clean: 1 -> 4 workers = 3.81x speedup (15.014s -> 3.94s)
- faulty: 1 -> 4 workers = 2.70x speedup (24.285s -> 8.978s)
