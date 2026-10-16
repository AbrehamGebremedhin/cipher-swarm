| config | wall s | done | dead | skip | retries | kills | coverage | wrong | caught | missed | false-ref | leaked | dups | tokens |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| clean-w1 | 48.37 | 842 | 12 | 12 | 0 | 0 | 210/216 | 0 | 0 | 0 | 0 | 0 | 0 | 148940 |
| clean-w4 | 12.443 | 842 | 12 | 12 | 0 | 0 | 210/216 | 0 | 0 | 0 | 0 | 0 | 0 | 148940 |
| faulty-w1 | 75.018 | 836 | 15 | 15 | 57 | 26 | 206/216 | 36 | 36 | 0 | 0 | 0 | 0 | 195226 |
| faulty-w4 | 18.415 | 840 | 13 | 13 | 41 | 9 | 207/216 | 34 | 34 | 0 | 0 | 0 | 0 | 192977 |

- clean: 1 -> 4 workers = 3.89x speedup (48.37s -> 12.443s)
- faulty: 1 -> 4 workers = 4.07x speedup (75.018s -> 18.415s)
