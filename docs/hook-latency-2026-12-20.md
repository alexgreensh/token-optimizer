# Hook latency measured on 2026-12-20

**9 of 47 blocking hooks stayed below 60 ms p95 on both warm profiles.** Claude PostToolUse Edit went from 305.274 to 93.570 ms on the small warm profile.

Run `python3.14 scripts/bench_hooks.py -n 5` at the repository root. Each cell shows **p50 / p95 in milliseconds** for the previous speed pass → this pass. The first numbers are the published results from the earlier run in `4bc75239`. With five samples the nearest-rank p95 is the slowest sample. Runs were separate, so machine load and scheduling also affect the differences.

Cold starts use a fresh home and snapshot directory. Warm starts reuse a primed profile. The OS file cache stays in place. The small and large transcripts contain 2 and 13,000 user records respectively. The large fixture repeats identical text, so it benefits more from redaction reuse than varied conversations will. Each host selects its installed interpreter. Times include shell and interpreter startup. PreCompact sums both blocking commands. Host-asynchronous work appears separately. **Bold** marks current p95 at or above 60 ms.

## Blocking hook counts

| Profile | Measured | Before <60 ms | After <60 ms | After <30 ms | Faster p95 |
|---|---:|---:|---:|---:|---:|
| Small warm | 47 | 5 | 17 | 0 | 36 |
| Small cold | 47 | 2 | 11 | 0 | 32 |
| Large warm | 47 | 4 | 10 | 0 | 42 |
| Large cold | 47 | 2 | 8 | 0 | 41 |

## Where time went

The import and CPU figures below are individual profiling samples, separate from the benchmark. They compare the working tree after the regression repairs with the optimized paths.

* **Edit** deferred source parsing and credential imports until cache content or marker metadata needs them. In the small Edit sample, cumulative `read_cache` import time fell from 18.070 to 1.833 ms. The hook still refuses to store content if the redactor cannot load.
* **SessionStart** deferred unused adapters and report dependencies. Cumulative `measure` import time fell from 65.719 to 47.494 ms in the small sample.
* **Stop** retained each message and its source while reusing the last bounded redaction within an extraction. A Python 3.14 cProfile replay of large Stop measured 589.651 → 31.355 ms in the direction scan during tuning. Codex can read a bounded suffix when it contains enough valid records. Sparse tails and indexed files keep the original reader.

## Where p95 increased

**Small warm** slowed in 11 blocking cases. The largest increase was Claude PreCompact, from 93.025 to 107.912 ms.

**Small cold** slowed in 15 blocking cases. The largest increase was Codex Stop, from 1038.759 to 1108.823 ms.

**Large warm** slowed in 5 blocking cases. The largest increase was Claude PreCompact, from 101.641 to 133.250 ms.

**Large cold** slowed in 6 blocking cases. The largest increase was Claude PreCompact, from 118.599 to 163.832 ms.

The tables below show the individual changes, including the three asynchronous commands.

## Cost still paid before returning

* Every invocation starts a shell and Python. Cold checkouts also fill a per-user bytecode cache. The compiler gate still validates all required files. PreCompact runs two blocking commands.
* SessionStart, UserPromptSubmit, Stop, StopFailure and PostCompact load the measurement engine. Restores, warnings and checkpoint writes can affect the next turn. SessionEnd writes the end marker before launching the flush worker.
* Tool hooks check delivery, repeat commands and cache validity. Edits still publish their activity and file markers before returning. Queued non-edit activity drains before checkpoint reads, at the 32-entry threshold or during background collection.
* Bridges still check command eligibility, update session tallies and persist subagent events. End-to-end times include scheduling and storage delays. The benchmark cannot attribute each outlier to a specific operation.

## Blocking commands

### Claude

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| PreToolUse Read | 60.634/61.442 → 71.064/**73.324** | 172.467/184.494 → 194.510/**202.097** | 94.891/117.563 → 90.674/**117.205** | 230.722/234.624 → 186.690/**192.784** |
| PreToolUse MCP | 43.121/43.559 → 52.622/54.558 | 93.481/112.047 → 94.772/**96.442** | 47.238/49.605 → 62.527/**63.264** | 86.314/94.199 → 112.919/**122.943** |
| PreCompact | 89.360/93.025 → 102.508/**107.912** | 113.959/119.743 → 136.087/**139.607** | 100.792/101.641 → 127.443/**133.250** | 113.596/118.599 → 156.651/**163.832** |
| SessionStart | 287.402/303.834 → 129.251/**137.719** | 854.347/888.366 → 906.835/**919.331** | 321.559/337.047 → 154.125/**159.484** | 2126.760/2256.085 → 1526.297/**1561.316** |
| SubagentStart | 44.302/45.632 → 56.484/57.773 | 87.820/92.380 → 110.110/**114.631** | 45.318/48.441 → 72.298/**73.859** | 101.413/103.322 → 127.710/**139.580** |
| Stop | 174.317/184.005 → 164.053/**165.508** | 882.774/963.714 → 867.443/**917.729** | 663.383/676.631 → 238.714/**240.937** | 2573.025/2636.388 → 1589.442/**1732.694** |
| SessionEnd | 97.128/109.251 → 82.715/**88.120** | 206.048/210.291 → 139.926/**149.250** | 78.277/84.164 → 78.370/**80.451** | 150.730/170.729 → 129.843/**146.989** |
| StopFailure | 180.950/183.914 → 152.213/**169.571** | 921.638/1007.849 → 955.595/**1006.097** | 795.190/938.329 → 285.588/**355.030** | 1618.656/1661.252 → 1040.061/**1131.574** |
| UserPromptSubmit | 146.519/152.849 → 128.702/**131.215** | 957.087/962.883 → 897.424/**923.468** | 174.544/176.451 → 135.916/**138.517** | 1930.488/2224.868 → 1170.614/**1273.077** |
| PostToolUse Agent | 58.852/61.868 → 65.207/**67.182** | 100.261/103.399 → 111.033/**116.923** | 60.211/63.068 → 57.170/59.491 | 104.217/107.662 → 99.967/**120.479** |
| PostToolUse Bash | 100.224/103.179 → 88.970/**90.873** | 261.112/264.194 → 200.089/**215.661** | 101.843/103.100 → 90.515/**97.997** | 275.783/287.555 → 206.671/**208.697** |
| PostToolUse Edit | 178.007/305.274 → 92.519/**93.570** | 242.458/471.796 → 193.477/**228.865** | 95.635/106.602 → 79.190/**84.015** | 235.516/238.049 → 183.791/**192.133** |
| PostToolUse Glob | 75.612/87.581 → 80.419/**83.969** | 277.868/388.507 → 173.984/**180.913** | 67.694/68.508 → 65.523/**70.594** | 145.961/154.352 → 153.399/**162.655** |
| PostToolUse Grep | 68.365/70.004 → 79.776/**82.454** | 149.329/160.583 → 171.696/**179.657** | 65.931/67.232 → 60.315/**65.043** | 141.374/143.479 → 134.580/**136.524** |
| PostToolUse MultiEdit | 90.772/92.692 → 90.604/**92.516** | 236.145/242.382 → 190.610/**195.182** | 90.384/92.285 → 66.381/**68.423** | 228.699/229.274 → 157.983/**174.577** |
| PostToolUse NotebookEdit | 89.909/92.535 → 95.124/**96.032** | 235.191/243.558 → 197.471/**199.684** | 93.951/96.247 → 66.454/**71.227** | 240.069/261.259 → 150.652/**166.072** |
| PostToolUse PowerShell | 67.016/68.485 → 76.621/**78.783** | 146.490/159.939 → 161.602/**162.733** | 64.910/69.419 → 62.861/**65.911** | 146.580/154.387 → 136.789/**141.335** |
| PostToolUse Read | 68.010/70.973 → 76.952/**79.656** | 152.266/158.427 → 166.927/**168.298** | 72.332/73.654 → 70.838/**71.979** | 160.815/162.831 → 141.529/**151.148** |
| PostToolUse Write | 83.070/91.136 → 82.560/**84.246** | 221.536/226.552 → 192.462/**253.722** | 92.862/93.747 → 68.932/**73.801** | 229.872/242.590 → 163.126/**167.877** |
| PostToolUse MCP | 85.869/87.814 → 89.166/**90.912** | 230.607/235.162 → 224.367/**244.757** | 97.184/97.831 → 77.391/**79.792** | 245.637/258.820 → 201.657/**210.508** |
| PostToolUseFailure Bash | 84.338/85.011 → 78.248/**81.150** | 227.738/228.672 → 175.296/**183.665** | 95.159/98.135 → 67.006/**67.905** | 252.651/254.675 → 146.875/**153.355** |
| PostToolUseFailure PowerShell | 90.184/93.028 → 80.399/**82.569** | 229.190/242.787 → 178.633/**188.419** | 95.872/96.621 → 68.023/**68.657** | 250.537/254.658 → 148.333/**153.900** |
| PostCompact | 141.630/148.873 → 121.169/**124.355** | 879.028/888.651 → 878.961/**927.455** | 1109.480/1162.008 → 320.200/**407.721** | 2492.385/2855.532 → 1310.670/**1354.017** |
| CwdChanged | 53.185/55.631 → 56.593/57.391 | 79.570/81.790 → 92.219/**96.050** | 59.188/60.650 → 52.306/53.763 | 93.036/97.521 → 83.382/**84.309** |

### Codex

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| Stop | 207.690/211.923 → 191.189/**205.222** | 1010.211/1038.759 → 982.002/**1108.823** | 426.029/471.347 → 248.824/**260.667** | 3198.185/3325.330 → 2555.557/**2636.573** |
| SessionStart | 307.904/308.263 → 101.322/**115.372** | 992.709/1014.591 → 867.165/**890.742** | 305.188/307.027 → 135.895/**145.717** | 2224.603/2302.988 → 1797.044/**1862.229** |
| UserPromptSubmit | 147.325/150.406 → 107.916/**111.400** | 967.607/985.835 → 814.245/**863.900** | 299.087/302.246 → 120.058/**129.166** | 2100.034/2323.109 → 1970.253/**2026.514** |
| SubagentStart | 59.067/61.688 → 45.020/50.148 | 114.516/116.483 → 92.588/**97.388** | 58.039/63.081 → 62.107/**65.568** | 110.322/115.322 → 121.356/**123.004** |
| SubagentStop | 90.007/92.617 → 83.062/**89.883** | 145.339/146.388 → 94.708/**149.633** | 91.682/95.508 → 88.851/**90.106** | 149.485/155.020 → 143.632/**151.774** |
| PostToolUse Bash | 146.723/149.844 → 90.119/**95.016** | 260.154/273.660 → 200.749/**207.795** | 149.187/151.917 → 132.800/**140.864** | 260.042/266.897 → 202.068/**237.841** |
| PreToolUse Bash | 58.890/60.612 → 45.236/46.160 | 123.950/133.701 → 100.042/**103.102** | 63.509/66.957 → 63.061/**64.555** | 131.800/137.432 → 119.344/**123.394** |

### Cursor

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| sessionStart | 70.051/72.655 → 40.859/41.282 | 65.467/105.300 → 38.496/41.153 | 73.002/76.361 → 57.475/58.970 | 71.326/127.945 → 51.237/52.504 |
| preToolUse Read | 71.958/73.296 → 52.318/54.496 | 75.122/85.011 → 55.606/59.885 | 82.190/85.228 → 73.052/**73.468** | 81.232/91.462 → 74.280/**78.522** |
| preToolUse Shell | 70.936/72.473 → 45.955/50.097 | 70.183/71.053 → 45.365/45.982 | 80.181/83.740 → 58.982/**60.439** | 80.611/82.852 → 58.565/59.806 |
| postToolUse | 68.300/70.232 → 45.587/49.833 | 66.122/69.172 → 45.173/49.471 | 83.406/84.210 → 54.234/56.472 | 78.046/83.055 → 51.413/54.391 |
| preCompact | 68.241/69.670 → 56.389/57.906 | 65.785/67.992 → 62.887/**106.957** | 100.194/108.487 → 84.886/**87.284** | 97.044/98.579 → 74.593/**79.380** |
| stop | 89.980/97.203 → 72.180/**78.538** | 91.739/119.173 → 51.971/**81.830** | 90.949/110.690 → 60.410/**65.875** | 105.198/110.473 → 56.905/**67.878** |
| sessionEnd | 126.110/130.039 → 95.998/**128.882** | 122.130/128.863 → 75.641/**81.751** | 127.397/135.878 → 84.413/**93.208** | 129.859/137.093 → 73.410/**75.526** |
| afterAgentResponse | 86.202/107.682 → 59.565/**70.034** | 88.668/93.951 → 57.009/**71.933** | 101.948/138.801 → 59.385/**63.481** | 97.448/104.381 → 58.022/**62.581** |
| postToolUseFailure | 73.815/78.033 → 60.146/**61.347** | 80.646/84.807 → 65.303/**70.008** | 80.213/83.349 → 67.024/**71.722** | 81.762/86.720 → 71.625/**81.582** |
| afterShellExecution | 59.979/61.478 → 35.341/37.295 | 59.951/63.154 → 35.129/37.828 | 69.322/69.635 → 48.327/52.038 | 69.510/71.278 → 49.470/52.984 |
| subagentStart | 67.639/68.728 → 44.333/48.846 | 65.383/67.023 → 37.462/38.980 | 74.406/76.654 → 55.771/57.875 | 72.474/73.195 → 52.617/55.456 |
| subagentStop | 64.510/65.788 → 38.331/41.989 | 60.330/60.876 → 36.314/37.362 | 67.918/72.216 → 47.446/49.651 | 68.519/70.094 → 48.720/49.877 |

### Antigravity

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| PreToolUse run_command | 64.316/66.029 → 53.005/54.153 | 67.522/70.471 → 51.927/54.910 | 69.646/73.423 → 62.008/**64.765** | 70.698/71.935 → 62.793/**68.070** |
| SessionStart | 41.313/44.115 → 34.675/35.247 | 40.612/43.489 → 35.099/37.125 | 45.497/45.810 → 41.494/42.009 | 44.464/45.351 → 40.700/42.040 |
| PreInvocation | 41.817/42.071 → 33.767/36.305 | 41.700/42.337 → 34.167/35.838 | 45.145/47.803 → 41.080/42.765 | 47.470/48.894 → 41.224/41.318 |
| Stop | 60.854/76.010 → 50.100/50.635 | 66.258/73.501 → 47.794/49.308 | 61.955/70.093 → 49.035/54.838 | 73.546/103.598 → 60.775/**67.106** |


## Host-asynchronous commands

### Claude

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| PreToolUse Agent | 106.876/112.487 → 101.991/**104.547** | 696.707/725.659 → 840.461/**857.831** | 126.380/141.505 → 91.994/**93.741** | 1832.246/2126.673 → 957.223/**1196.014** |
| PreToolUse Task | 117.881/150.356 → 100.177/**105.520** | 793.263/835.761 → 837.060/**857.327** | 138.601/148.381 → 126.432/**128.318** | 1744.470/1813.503 → 1144.416/**1187.387** |
| PreCompact | 146.948/155.507 → 142.000/**143.100** | 781.216/791.431 → 811.022/**864.451** | 958.789/968.231 → 368.772/**391.144** | 1546.757/1604.152 → 1105.890/**1152.372** |
