| command | runs | exit | parses | equal to the API body | difference |
|---|---|---|---|---|---|
| app get | 1 | 0 | yes | yes |  |
| app history | 2 | 0 | yes | yes |  |
| app logs | 5 | -2,0,1 | yes | yes |  |
| app pods | 2 | 0 | yes | yes |  |
| app remove | 1 | 0 | yes | n/a |  |
| app restart | 1 | 0 | yes | n/a |  |
| app rollback | 1 | 0 | yes | n/a |  |
| app set-max-runtime | 1 | 0 | yes | n/a |  |
| app sources | 2 | 0 | yes | no | [direct] the CLI prints a bare array of 23 items; the API body is an object with items and next_page_token (the items are equal); [direct] $: CLI [{"id": "a01", "kind": "app", "protocol": "tcp"}, {"id": "a02", "kind... vs API {"items": [{"id": "a01", "kind": "app", "protocol": "tcp"}, {"id": "a...; [pages] the CLI prints a bare array of 23 items; the API body is an object with items and next_page_ |
| app start | 1 | 0 | yes | n/a |  |
| app status | 1 | 0 | yes | yes |  |
| app stop | 1 | 0 | yes | n/a |  |
| apps | 4 | 0 | yes | yes |  |
| cert add | 1 | 0 | yes | n/a |  |
| cert get | 1 | 0 | yes | yes |  |
| cert list | 2 | 0 | yes | yes |  |
| cert remove | 1 | 0 | yes | n/a |  |
| cluster backup | 2 | 0 | yes | n/a |  |
| cluster resources | 1 | 0 | yes | yes |  |
| cluster restore-authority | 1 | 0 | yes | n/a |  |
| cluster status | 1 | 0 | yes | yes |  |
| context add | 1 | 0 | yes | n/a |  |
| context list | 1 | 0 | yes | n/a |  |
| context use | 2 | 0 | yes | n/a |  |
| costs | 4 | 0 | yes | yes |  |
| deploy | 3 | 0 | yes | n/a |  |
| events | 12 | -2,0,1,130 | yes | no | [--limit 3] $.next_page_token: CLI null vs API "pc1.z4Og_lZoEK7KwIfAGwJhpGad3rPAqBma-DdGsfLcJ1cAMw" |
| init | 1 | 0 | yes | n/a |  |
| install | 1 | 0 | yes | n/a |  |
| job get | 1 | 0 | yes | yes |  |
| job pause | 1 | 0 | yes | n/a |  |
| job remove | 1 | 0 | yes | n/a |  |
| job resume | 1 | 0 | yes | n/a |  |
| job run cancel | 1 | 0 | yes | n/a |  |
| job run get | 1 | 0 | yes | yes |  |
| job run logs | 2 | -2,0 | yes | yes |  |
| job runs | 5 | 0 | yes | no | [--limit 5] $.next_page_token: CLI null vs API "pc1.EFsj9cGw1BmGePaLuR0hXIR7fThqD1rskYGLCDuM76QBMTc5NzQyMzE4NDMzOTpy... |
| job trigger | 1 | 0 | yes | n/a |  |
| jobs | 2 | 0 | yes | yes |  |
| join | 1 | 0 | yes | n/a |  |
| local-webhook create | 1 | 0 | yes | n/a |  |
| local-webhook delete | 1 | 0 | yes | n/a |  |
| local-webhook deliveries | 1 | 0 | yes | yes |  |
| local-webhook list | 1 | 0 | yes | yes |  |
| local-webhook test | 1 | 0 | yes | n/a |  |
| local-webhook update | 1 | 0 | yes | n/a |  |
| logs | 2 | 0,130 | yes | n/a |  |
| machine drain | 2 | 0 | yes | n/a |  |
| machine get | 1 | 0 | yes | yes |  |
| machine invite | 1 | 0 | yes | n/a |  |
| machine label | 1 | 0 | yes | yes |  |
| machine leave | 1 | 0 | yes | n/a |  |
| machine remove | 1 | 0 | yes | n/a |  |
| machine-scale get | 1 | 0 | yes | yes |  |
| machine-scale remove | 1 | 0 | yes | n/a |  |
| machines | 4 | 0 | yes | yes |  |
| prices get | 1 | 0 | yes | yes |  |
| prices remove | 1 | 0 | yes | n/a |  |
| restart | 1 | 0 | yes | n/a |  |
| secret get | 1 | 0 | yes | yes |  |
| secret list | 2 | 0 | yes | yes |  |
| secret remove | 1 | 0 | yes | n/a |  |
| secret set | 1 | 0 | yes | yes |  |
| start | 1 | 0 | yes | n/a |  |
| status | 5 | 0,1 | no | yes | [daemon stopped] stdout is empty |
| stop | 1 | 0 | yes | n/a |  |
| token create | 1 | 0 | yes | n/a |  |
| token list | 2 | 0 | yes | yes |  |
| token revoke | 1 | 0 | yes | n/a |  |
| uninstall | 1 | 0 | yes | n/a |  |
| usage | 6 | 0 | yes | yes |  |
| version | 3 | 0 | yes | yes |  |
| volume get | 1 | 0 | yes | yes |  |
| volume remove | 1 | 0 | yes | n/a |  |
| volumes | 2 | 0 | yes | yes |  |
| webhook deliveries | 2 | 0 | yes | no | [direct] the CLI prints a bare array of 1 items; the API body is an object with items and next_page_token (the items are equal); [direct] $: CLI [{"attempts": 9, "event_id": 87, "id": "wh01:87", "last_attempt_at": ... vs API {"items": [{"attempts": 9, "event_id": 87, "id": "wh01:87", "last_att...; [pages] the CLI prints a bare array of 1 items; the API body is an object with items and next_page_to |
| webhook get | 1 | 0 | yes | yes |  |
| webhook list | 2 | 0 | yes | no | [direct] the CLI prints a bare array of 23 items; the API body is an object with items and next_page_token (the items are equal); [direct] $: CLI [{"events": ["app.updated"], "id": "wh01", "infrastructure": false, "... vs API {"items": [{"events": ["app.updated"], "id": "wh01", "infrastructure"...; [pages] the CLI prints a bare array of 23 items; the API body is an object with items and next_page_ |
| webhook remove | 1 | 0 | yes | n/a |  |
| webhook test | 1 | 0 | yes | n/a |  |
