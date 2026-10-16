| config | wall s | done | dead | skip | retries | kills | coverage | wrong | caught | missed | false-ref | leaked | dups | tokens |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| clean-w1 | 51.703 | 895 | 12 | 12 | 0 | 0 | 210/216 | 0 | 0 | 0 | 0 | 0 | 0 | 158742 |
| clean-w4 | 13.352 | 895 | 12 | 12 | 0 | 0 | 210/216 | 0 | 0 | 0 | 0 | 0 | 0 | 158742 |
| faulty-w1 | 76.225 | 891 | 14 | 14 | 58 | 26 | 207/216 | 33 | 33 | 0 | 0 | 0 | 0 | 205870 |
| faulty-w4 | 20.783 | 893 | 13 | 13 | 45 | 10 | 206/216 | 37 | 37 | 0 | 0 | 0 | 0 | 207156 |

- clean: 1 -> 4 workers = 3.87x speedup (51.703s -> 13.352s)
- faulty: 1 -> 4 workers = 3.67x speedup (76.225s -> 20.783s)
