Пояснення: `replica` / `primary` = HTTP 200 з цього вузла, `503` = контрольована відмова (read_only_mode або strict read без Primary).

#### Підсумок по фазах

| Фаза | Eventual-читання | Strict-читання | Записи |
|---|---|---|---|
| Норма | replica 345 | primary 171 | primary 170 |
| Replica недоступна | primary 572 | primary 301 | primary 300 |
| Обидва вузли працюють | primary 113, replica 343 | primary 228 | primary 225 |
| Primary недоступний | replica 612 | 503 296 | 503 296 |
| Після відновлення Primary | replica 480 | primary 239 | primary 235 |

#### Посекундно

| Секунда | Подія | Eventual-читання | Strict-читання | Записи |
|---|---|---|---|---|
| 0 |  | replica 70 | primary 34 | primary 34 |
| 1 |  | replica 68 | primary 34 | primary 34 |
| 2 |  | replica 68 | primary 34 | primary 34 |
| 3 |  | replica 68 | primary 33 | primary 33 |
| 4 |  | replica 71 | primary 36 | primary 35 |
| 5 | stop db-replica | primary 40, replica 16 | primary 34 | primary 34 |
| 6 |  | primary 51 | primary 34 | primary 34 |
| 7 |  | primary 48 | primary 32 | primary 32 |
| 8 |  | primary 63 | primary 31 | primary 34 |
| 9 |  | primary 72 | primary 36 | primary 34 |
| 10 |  | primary 64 | primary 32 | primary 32 |
| 11 |  | primary 68 | primary 34 | primary 34 |
| 12 |  | primary 72 | primary 36 | primary 35 |
| 13 |  | primary 62 | primary 31 | primary 31 |
| 14 |  | primary 72 | primary 35 | primary 34 |
| 15 | start db-replica | primary 68 | primary 34 | primary 35 |
| 16 |  | primary 69 | primary 34 | primary 34 |
| 17 |  | primary 72 | primary 36 | primary 36 |
| 18 |  | primary 52, replica 16 | primary 34 | primary 34 |
| 19 |  | primary 45, replica 19 | primary 33 | primary 32 |
| 20 |  | primary 16, replica 52 | primary 34 | primary 34 |
| 21 |  | replica 67 | primary 34 | primary 34 |
| 22 |  | replica 66 | primary 32 | primary 32 |
| 23 |  | replica 68 | primary 34 | primary 34 |
| 24 |  | replica 55 | primary 27 | primary 25 |
| 25 | stop db | replica 68 | 503 28, primary 6 | 503 29, primary 5 |
| 26 |  | replica 67 | 503 32 | 503 32 |
| 27 |  | replica 68 | 503 32 | 503 32 |
| 28 |  | replica 64 | 503 32 | 503 32 |
| 29 |  | replica 71 | 503 34 | 503 34 |
| 30 |  | replica 67 | 503 32 | 503 34 |
| 31 |  | replica 68 | 503 34 | 503 34 |
| 32 |  | replica 72 | 503 33 | 503 33 |
| 33 |  | replica 67 | 503 33 | 503 31 |
| 34 |  | replica 68 | 503 34 | 503 34 |
| 35 | start db | replica 65 | 503 19, primary 5 | 503 21, primary 3 |
| 36 |  | replica 72 | primary 23 | primary 22 |
| 37 |  | replica 68 | primary 34 | primary 33 |
| 38 |  | replica 72 | primary 36 | primary 33 |
| 39 |  | replica 68 | primary 34 | primary 33 |
| 40 |  | replica 67 | primary 33 | primary 33 |
| 41 |  | replica 72 | primary 35 | primary 36 |
| 42 |  | replica 64 | primary 33 | primary 32 |
| 43 |  | replica 69 | primary 34 | primary 34 |
| 44 |  | replica 68 | primary 34 | primary 34 |
