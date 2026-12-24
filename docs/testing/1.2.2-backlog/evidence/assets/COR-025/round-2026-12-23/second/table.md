| command | runs | exit | parses | equal to the API body | plain text ok | difference |
|---|---|---|---|---|---|---|
| app get | 1 | 0 | yes | yes | yes |  |
| app history | 2 | 0 | yes | yes | yes |  |
| app logs | 5 | -2,0,1 | yes | yes | yes |  |
| app pods | 2 | 0 | yes | yes | yes |  |
| app remove | 1 | 0 | yes | n/a | - |  |
| app restart | 1 | 0 | yes | n/a | - |  |
| app rollback | 1 | 0 | yes | n/a | - |  |
| app set-max-runtime | 1 | 0 | yes | n/a | - |  |
| app sources | 2 | 0 | yes | yes | yes |  |
| app start | 1 | 0 | yes | n/a | - |  |
| app status | 1 | 0 | yes | yes | yes |  |
| app stop | 1 | 0 | yes | n/a | - |  |
| apps | 5 | 0 | - | yes | yes |  |
| cert add | 1 | 0 | yes | n/a | - |  |
| cert get | 1 | 0 | yes | yes | yes |  |
| cert list | 3 | 0 | - | yes | yes |  |
| cert remove | 1 | 0 | yes | n/a | - |  |
| cluster backup | 2 | 0 | yes | n/a | - |  |
| cluster resources | 1 | 0 | yes | yes | yes |  |
| cluster restore-authority | 1 | 0 | yes | n/a | - |  |
| cluster status | 1 | 0 | yes | yes | yes |  |
| context add | 1 | 0 | yes | n/a | - |  |
| context list | 2 | 0 | yes | yes | yes |  |
| context use | 2 | 0 | yes | n/a | - |  |
| deploy | 3 | 0 | yes | n/a | - |  |
| events | 13 | -2,0,1,130 | - | yes | yes |  |
| init | 1 | 0 | yes | n/a | - |  |
| install | 1 | 0 | yes | n/a | - |  |
| job get | 1 | 0 | yes | yes | yes |  |
| job pause | 1 | 0 | yes | n/a | - |  |
| job remove | 1 | 0 | yes | n/a | - |  |
| job resume | 1 | 0 | yes | n/a | - |  |
| job run cancel | 1 | 0 | yes | n/a | - |  |
| job run get | 1 | 0 | yes | yes | yes |  |
| job run logs | 2 | -2,0 | yes | yes | yes |  |
| job runs | 7 | 0 | - | yes | yes |  |
| job trigger | 1 | 0 | yes | n/a | - |  |
| jobs | 3 | 0 | - | yes | yes |  |
| join | 1 | 0 | yes | n/a | - |  |
| local-webhook create | 1 | 0 | yes | n/a | - |  |
| local-webhook delete | 1 | 0 | yes | n/a | - |  |
| local-webhook deliveries | 1 | 0 | yes | yes | yes |  |
| local-webhook list | 2 | 0 | - | yes | yes |  |
| local-webhook test | 1 | 0 | yes | n/a | - |  |
| local-webhook update | 1 | 0 | yes | n/a | - |  |
| logs | 2 | 0,130 | yes | n/a | yes |  |
| machine drain | 2 | 0 | yes | n/a | - |  |
| machine get | 2 | 0 | yes | yes | yes |  |
| machine invite | 1 | 0 | yes | n/a | - |  |
| machine label | 1 | 0 | yes | yes | - |  |
| machine leave | 1 | 0 | yes | n/a | - |  |
| machine remove | 1 | 0 | yes | n/a | - |  |
| machine-scale get | 1 | 0 | yes | yes | yes |  |
| machine-scale remove | 1 | 0 | yes | n/a | - |  |
| machines | 5 | 0 | - | yes | yes |  |
| quota get | 2 | 0 | yes | yes | yes |  |
| quota remove | 1 | 0 | yes | n/a | - |  |
| quota set | 1 | 0 | yes | yes | - |  |
| quotas | 3 | 0 | - | yes | yes |  |
| restart | 1 | 0 | yes | n/a | - |  |
| secret get | 1 | 0 | yes | yes | yes |  |
| secret list | 3 | 0 | - | yes | yes |  |
| secret remove | 1 | 0 | yes | n/a | - |  |
| secret set | 1 | 0 | yes | yes | - |  |
| start | 1 | 0 | yes | n/a | - |  |
| status | 5 | 0,1 | no | yes | no | [daemon stopped] stdout is empty; [plain left the cluster (m3)] fields of --json not printed: ['error.code', 'error.message']; [plain left the cluster (m3)] values that differ: ["local.message: the line holds 60 of 331 characters and ends 'cluster 8bf33bb7-75ea-482d-9b…'"] |
| stop | 1 | 0 | yes | n/a | - |  |
| token create | 1 | 0 | yes | n/a | - |  |
| token list | 3 | 0 | - | yes | yes |  |
| token revoke | 1 | 0 | yes | n/a | - |  |
| uninstall | 1 | 0 | yes | n/a | - |  |
| usage status | 1 | 0 | yes | yes | yes |  |
| usage test | 1 | 0 | yes | n/a | - |  |
| version | 3 | 0 | yes | yes | yes |  |
| volume get | 1 | 0 | yes | yes | yes |  |
| volume remove | 1 | 0 | yes | n/a | - |  |
| volumes | 3 | 0 | - | yes | yes |  |
| webhook deliveries | 2 | 0 | yes | yes | yes |  |
| webhook get | 1 | 0 | yes | yes | yes |  |
| webhook list | 3 | 0 | - | yes | yes |  |
| webhook remove | 1 | 0 | yes | n/a | - |  |
| webhook test | 1 | 0 | yes | n/a | - |  |
