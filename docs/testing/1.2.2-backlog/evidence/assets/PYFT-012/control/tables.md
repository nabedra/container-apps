## control

| case | verdict | after answer (s) | close() (s) | threads end (s) | state at close | ready pods at close | converged after close (s) | revision before/answer/end | history before/end | pods scheduled | containers (create, start) | load at start |
|---|---|---:|---:|---:|---|---|---:|---|---|---:|---|---:|
| new-P1a-1 | FAIL N1 |  | 0.0512 | 0.12 | held, not committed | - | 27.9 | 90/91/91 | 0/1 | 3 | 3, 3 | 38.5 |
| new-P1b-1 | FAIL N1,K1,K2,K5,K6,K7 |  | 0.3983 | 0.498 | rolling_out | 0 |  | 92/93/93 | 0/1 | 3 | 0, 0 | 38.7 |
| new-P1x-1 | FAIL N1 |  | 0.0068 | 0.093 | held, not committed | - |  | 94/None/94 | 0/0 | 0 | 0, 0 | 36.9 |
| new-P2-1 | FAIL S1,N1,K1,K2,K5,K6,K7 | 1.0 | 0.7201 | 0.819 | rolling_out | 0 |  | 94/95/95 | 0/1 | 3 | 3, 3 | 37.0 |
| new-P3-1 | FAIL S1,N1,K1,K2,K5,K6,K7 | 3.02 | 1.9534 | 1.993 | rolling_out | 0 |  | 96/97/97 | 0/1 | 3 | 3, 3 | 34.9 |
| new-P4-1 | FAIL S1,N1,K1,K2,K5,K6,K7 | 6.24 | 0.0514 | 0.129 | rolling_out | 0 |  | 98/99/99 | 0/1 | 3 | 3, 3 | 37.5 |
| new-P5-1 | pass |  |  | 0.008 | rolling_out | 0 | 25.4 | 100/101/101 | 0/1 | 3 | 3, 3 | 33.5 |
| ref-new | pass |  |  |  | - | - | 0.0 | 85/86/86 | 0/1 | 3 | 3, 3 | 34.8 |
| ref-update | pass |  |  |  | - | - | 0.1 | 88/89/89 | 1/2 | 3 | 3, 3 | 33.9 |
| update-P1a-1 | FAIL N1,K1,K2,K5,K6,K7 |  | 0.1648 | 0.195 | held, not committed | 3 |  | 103/104/104 | 1/2 | 0 | 0, 0 | 24.4 |
| update-P1b-1 | FAIL N1,K1,K2,K5,K6,K7 |  | 0.1218 | 0.22 | pending | 3 |  | 106/107/107 | 1/2 | 1 | 1, 1 | 23.1 |
| update-P1x-1 | FAIL N1,K1,K5,K6,K7 |  | 1.5263 | 1.597 | held, not committed | 3 |  | 109/None/109 | 1/1 | 0 | 0, 0 | 19.2 |
| update-P2-1 | FAIL S1,T1,N1,K1,K2,K5,K6,K7 | 1.0 | 2.1129 | 2.212 | rolling_out | 3 |  | 111/112/112 | 1/2 | 1 | 1, 1 | 18.9 |
| update-P3-1 | FAIL S1,N1,K1,K2,K5,K6,K7 | 3.0 | 0.5707 | 0.67 | rolling_out | 3 |  | 114/115/115 | 1/2 | 1 | 1, 1 | 20.8 |
| update-P4-1 | FAIL S1,N1,K1,K2,K5,K6,K7 | 5.08 | 0.0721 | 0.147 | rolling_out | 3 |  | 117/118/118 | 1/2 | 1 | 1, 1 | 21.8 |
| update-P5-1 | pass |  |  | 0.005 | rolling_out | 3 | 109.4 | 120/121/121 | 1/2 | 3 | 3, 3 | 21.6 |

| group | cases | pass | converged after close min/median/max (s) | close() max (s) | threads end max (s) |
|---|---:|---:|---|---:|---:|
| new/P1a | 1 | 0 | 27.9 / 27.9 / 27.9 | 0.0512 | 0.12 |
| new/P1b | 1 | 0 | - | 0.3983 | 0.498 |
| new/P1x | 1 | 0 | - | 0.0068 | 0.093 |
| new/P2 | 1 | 0 | - | 0.7201 | 0.819 |
| new/P3 | 1 | 0 | - | 1.9534 | 1.993 |
| new/P4 | 1 | 0 | - | 0.0514 | 0.129 |
| new/P5 | 1 | 1 | 25.4 / 25.4 / 25.4 | - | 0.008 |
| ref-new | 1 | 1 | 0.0 / 0.0 / 0.0 | - | - |
| ref-update | 1 | 1 | 0.1 / 0.1 / 0.1 | - | - |
| update/P1a | 1 | 0 | - | 0.1648 | 0.195 |
| update/P1b | 1 | 0 | - | 0.1218 | 0.22 |
| update/P1x | 1 | 0 | - | 1.5263 | 1.597 |
| update/P2 | 1 | 0 | - | 2.1129 | 2.212 |
| update/P3 | 1 | 0 | - | 0.5707 | 0.67 |
| update/P4 | 1 | 0 | - | 0.0721 | 0.147 |
| update/P5 | 1 | 1 | 109.4 / 109.4 / 109.4 | - | 0.005 |

