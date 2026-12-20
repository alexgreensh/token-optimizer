# Hook latency on 2026-12-20

**Only Claude PreToolUse MCP and SubagentStart stayed below 60 ms p95 on both warm profiles.** That puts 2 of 47 blocking hooks under budget, down from 9 in the intermediate run and 4 in the first pass. None reached 30 ms. Claude PostToolUse Edit went from 305.274 to 63.418 ms on the small warm profile.

Run `python3.14 scripts/bench_hooks.py -n 5` from the repository root. The tables compare `4bc75239` → `a5533a38` in **p50 / p95 milliseconds**. The intermediate results remain in the previous report at `8b993f39`. **Bold** marks a current p95 of at least 60 ms.

With five samples, p95 is the slowest observation. Each command includes shell and interpreter startup. Hosts select their own interpreter. Each cold sample has a fresh home and snapshot. Warm samples reuse one primed home. The OS file cache stays in place. The 2-record and 13,000-record transcripts repeat identical text, so repeated decoding and redaction benefit more than on varied conversations.

The runs took place at different times. The sandbox denied the priority change, so the benchmark ran at normal priority. Shortly after the run, `uptime` reported a one-minute load average of 29.56. These wall times include scheduling delays. The measurements alone cannot separate those delays from changes in the code.

## Blocking hooks under budget

| Profile | First <60 | Intermediate <60 | Current <60 | Current <30 | Faster than first |
|---|---:|---:|---:|---:|---:|
| Small warm | 5 | 17 | 13 | 0 | 25 |
| Small cold | 2 | 11 | 9 | 0 | 31 |
| Large warm | 4 | 10 | 3 | 0 | 24 |
| Large cold | 2 | 8 | 0 | 0 | 30 |

## What still takes time

The numbers below come from separate Python 3.14 cProfile and import-time replays of the benchmark payloads. They identify work on the critical path. They cannot attribute individual p95 spikes.

* **Edit** still records activity and invalidates edited files before returning. A small Edit replay opened SQLite twice and called commit eight times. Other tools can queue activity until a read, collection, or the 32-entry threshold. Bash still checks repeated commands, redacts them and verifies output. Read checks delivery and file state. CwdChanged clears the read cache.
* **SessionStart and UserPromptSubmit** still check the required bytecode files, load the measurement engine and decide what guidance to return. Deferring report modules reduced cumulative `measure` import time in a small SessionStart replay from 45.512 to 33.878 ms. A fresh checkout also warms Python bytecode.
* **Stop, StopFailure and PostCompact** preserve synchronous checkpoint and warning behavior. From the intermediate pass to this one, large Stop state extraction took 92 → 41 ms on Claude and 69 → 24 ms on Codex. Large PostCompact quality parsing took 148 → 104 ms. All message positions still count. Sparse and indexed rollouts keep the full reader.
* **PreCompact** sums two blocking launches. **SessionEnd** writes the end marker and starts the detached worker. Subagent events can update logs and trigger immediate guidance.
* **Other bridges** launch an interpreter per invocation. Cursor maintains tallies, checks reads and captures compact state. Its session end starts both rollup and dashboard processes. Command rewrites check eligibility and executable availability before returning a decision.

## Largest p95 increases from the first pass

* Small warm slowed in 22 cases. Codex Stop had the largest increase, 211.923 → 405.465 ms.
* Small cold slowed in 16 cases. Codex SessionStart had the largest increase, 1014.591 → 3331.642 ms.
* Large warm slowed in 23 cases. Codex SubagentStop had the largest increase, 95.508 → 150.922 ms.
* Large cold slowed in 17 cases. Codex UserPromptSubmit had the largest increase, 2323.109 → 2379.059 ms.

## Warm p95 at or above 60 ms

These 45 blocking hooks missed the target on at least one warm profile. All three asynchronous commands also exceeded 60 ms on both warm profiles. They run separately from the host's blocking time.

* **Claude (22)** PreToolUse Read, PreCompact, SessionStart, Stop, SessionEnd, StopFailure, UserPromptSubmit, PostToolUse Agent, PostToolUse Bash, PostToolUse Edit, PostToolUse Glob, PostToolUse Grep, PostToolUse MultiEdit, PostToolUse NotebookEdit, PostToolUse PowerShell, PostToolUse Read, PostToolUse Write, PostToolUse MCP, PostToolUseFailure Bash, PostToolUseFailure PowerShell, PostCompact, CwdChanged.
* **Codex (7)** Stop, SessionStart, UserPromptSubmit, SubagentStart, SubagentStop, PostToolUse Bash, PreToolUse Bash.
* **Cursor (12)** sessionStart, preToolUse Read, preToolUse Shell, postToolUse, preCompact, stop, sessionEnd, afterAgentResponse, postToolUseFailure, afterShellExecution, subagentStart, subagentStop.
* **Antigravity (4)** PreToolUse run_command, SessionStart, PreInvocation, Stop.

## Blocking commands

### Claude

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| PreToolUse Read | 60.634/61.442 → 62.855/**66.672** | 172.467/184.494 → 167.988/**173.906** | 94.891/117.563 → 91.815/**112.967** | 230.722/234.624 → 200.147/**206.716** |
| PreToolUse MCP | 43.121/43.559 → 48.752/51.219 | 93.481/112.047 → 85.031/**86.066** | 47.238/49.605 → 57.166/58.868 | 86.314/94.199 → 107.590/**110.167** |
| PreCompact | 89.360/93.025 → 100.739/**107.038** | 113.959/119.743 → 126.186/**133.825** | 100.792/101.641 → 107.668/**109.021** | 113.596/118.599 → 145.441/**154.887** |
| SessionStart | 287.402/303.834 → 115.746/**128.761** | 854.347/888.366 → 954.465/**973.898** | 321.559/337.047 → 106.965/**112.676** | 2126.760/2256.085 → 1160.696/**1253.589** |
| SubagentStart | 44.302/45.632 → 51.769/53.000 | 87.820/92.380 → 90.560/**93.085** | 45.318/48.441 → 49.384/49.647 | 101.413/103.322 → 86.727/**88.278** |
| Stop | 174.317/184.005 → 162.078/**166.767** | 882.774/963.714 → 849.609/**868.708** | 663.383/676.631 → 179.152/**182.751** | 2573.025/2636.388 → 1081.659/**1120.940** |
| SessionEnd | 97.128/109.251 → 78.004/**83.930** | 206.048/210.291 → 140.275/**145.638** | 78.277/84.164 → 77.151/**93.006** | 150.730/170.729 → 131.193/**143.734** |
| StopFailure | 180.950/183.914 → 118.273/**127.341** | 921.638/1007.849 → 853.615/**1022.729** | 795.190/938.329 → 181.963/**190.469** | 1618.656/1661.252 → 899.159/**1176.775** |
| UserPromptSubmit | 146.519/152.849 → 89.897/**93.960** | 957.087/962.883 → 738.549/**758.046** | 174.544/176.451 → 151.985/**157.011** | 1930.488/2224.868 → 1107.476/**1218.669** |
| PostToolUse Agent | 58.852/61.868 → 48.839/50.206 | 100.261/103.399 → 84.739/**86.742** | 60.211/63.068 → 61.751/**66.857** | 104.217/107.662 → 110.294/**111.381** |
| PostToolUse Bash | 100.224/103.179 → 68.702/**70.840** | 261.112/264.194 → 157.414/**161.910** | 101.843/103.100 → 80.715/**85.265** | 275.783/287.555 → 188.762/**198.675** |
| PostToolUse Edit | 178.007/305.274 → 62.626/**63.418** | 242.458/471.796 → 141.310/**141.408** | 95.635/106.602 → 80.312/**91.739** | 235.516/238.049 → 170.343/**178.270** |
| PostToolUse Glob | 75.612/87.581 → 92.887/**94.970** | 277.868/388.507 → 117.115/**135.804** | 67.694/68.508 → 69.059/**71.735** | 145.961/154.352 → 145.341/**150.237** |
| PostToolUse Grep | 68.365/70.004 → 95.535/**102.464** | 149.329/160.583 → 175.228/**181.128** | 65.931/67.232 → 69.690/**73.191** | 141.374/143.479 → 148.898/**155.566** |
| PostToolUse MultiEdit | 90.772/92.692 → 119.420/**124.212** | 236.145/242.382 → 223.682/**237.316** | 90.384/92.285 → 75.424/**79.087** | 228.699/229.274 → 164.019/**168.182** |
| PostToolUse NotebookEdit | 89.909/92.535 → 111.545/**114.502** | 235.191/243.558 → 222.593/**231.304** | 93.951/96.247 → 71.929/**74.115** | 240.069/261.259 → 166.441/**168.643** |
| PostToolUse PowerShell | 67.016/68.485 → 98.464/**100.474** | 146.490/159.939 → 186.364/**193.303** | 64.910/69.419 → 61.576/**63.344** | 146.580/154.387 → 132.155/**137.968** |
| PostToolUse Read | 68.010/70.973 → 104.797/**107.216** | 152.266/158.427 → 193.400/**197.016** | 72.332/73.654 → 65.507/**67.882** | 160.815/162.831 → 137.954/**139.577** |
| PostToolUse Write | 83.070/91.136 → 101.625/**113.116** | 221.536/226.552 → 193.901/**210.542** | 92.862/93.747 → 71.749/**75.921** | 229.872/242.590 → 164.236/**169.606** |
| PostToolUse MCP | 85.869/87.814 → 100.955/**105.158** | 230.607/235.162 → 252.416/**257.035** | 97.184/97.831 → 72.994/**74.772** | 245.637/258.820 → 208.210/**214.433** |
| PostToolUseFailure Bash | 84.338/85.011 → 96.326/**97.162** | 227.738/228.672 → 194.460/**200.623** | 95.159/98.135 → 68.469/**74.623** | 252.651/254.675 → 148.298/**149.980** |
| PostToolUseFailure PowerShell | 90.184/93.028 → 88.815/**93.448** | 229.190/242.787 → 196.286/**204.515** | 95.872/96.621 → 70.310/**71.770** | 250.537/254.658 → 144.254/**151.188** |
| PostCompact | 141.630/148.873 → 147.524/**155.714** | 879.028/888.651 → 1100.657/**1146.146** | 1109.480/1162.008 → 181.765/**260.034** | 2492.385/2855.532 → 1054.083/**1103.244** |
| CwdChanged | 53.185/55.631 → 67.362/**69.320** | 79.570/81.790 → 111.153/**114.451** | 59.188/60.650 → 47.093/48.138 | 93.036/97.521 → 76.301/**94.566** |

### Codex

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| Stop | 207.690/211.923 → 303.656/**405.465** | 1010.211/1038.759 → 1225.295/**1299.662** | 426.029/471.347 → 202.939/**203.689** | 3198.185/3325.330 → 2233.534/**2256.073** |
| SessionStart | 307.904/308.263 → 175.903/**240.850** | 992.709/1014.591 → 1206.715/**3331.642** | 305.188/307.027 → 228.408/**247.935** | 2224.603/2302.988 → 1559.398/**1722.769** |
| UserPromptSubmit | 147.325/150.406 → 214.400/**222.097** | 967.607/985.835 → 1246.507/**1330.105** | 299.087/302.246 → 155.157/**169.630** | 2100.034/2323.109 → 2239.564/**2379.059** |
| SubagentStart | 59.067/61.688 → 80.100/**81.263** | 114.516/116.483 → 143.213/**157.000** | 58.039/63.081 → 83.260/**84.486** | 110.322/115.322 → 140.785/**145.156** |
| SubagentStop | 90.007/92.617 → 91.605/**92.706** | 145.339/146.388 → 141.964/**143.387** | 91.682/95.508 → 97.877/**150.922** | 149.485/155.020 → 186.742/**199.050** |
| PostToolUse Bash | 146.723/149.844 → 91.114/**94.040** | 260.154/273.660 → 242.812/**254.752** | 149.187/151.917 → 140.425/**155.692** | 260.042/266.897 → 255.043/**259.025** |
| PreToolUse Bash | 58.890/60.612 → 55.929/59.344 | 123.950/133.701 → 110.900/**116.194** | 63.509/66.957 → 82.455/**90.503** | 131.800/137.432 → 160.221/**161.754** |

### Cursor

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| sessionStart | 70.051/72.655 → 49.623/51.509 | 65.467/105.300 → 45.940/47.968 | 73.002/76.361 → 69.651/**71.969** | 71.326/127.945 → 66.299/**71.187** |
| preToolUse Read | 71.958/73.296 → 62.532/**69.922** | 75.122/85.011 → 60.380/**64.280** | 82.190/85.228 → 88.498/**91.038** | 81.232/91.462 → 85.283/**87.070** |
| preToolUse Shell | 70.936/72.473 → 53.753/55.522 | 70.183/71.053 → 56.879/58.943 | 80.181/83.740 → 76.127/**86.455** | 80.611/82.852 → 82.170/**90.094** |
| postToolUse | 68.300/70.232 → 47.681/51.408 | 66.122/69.172 → 47.325/49.145 | 83.406/84.210 → 73.369/**87.355** | 78.046/83.055 → 75.992/**77.983** |
| preCompact | 68.241/69.670 → 45.642/47.455 | 65.785/67.992 → 44.145/45.837 | 100.194/108.487 → 101.955/**115.282** | 97.044/98.579 → 84.918/**99.368** |
| stop | 89.980/97.203 → 68.346/**70.492** | 91.739/119.173 → 60.070/**68.577** | 90.949/110.690 → 78.000/**83.519** | 105.198/110.473 → 87.114/**89.320** |
| sessionEnd | 126.110/130.039 → 77.470/**84.420** | 122.130/128.863 → 74.018/**84.820** | 127.397/135.878 → 141.508/**147.368** | 129.859/137.093 → 82.671/**93.277** |
| afterAgentResponse | 86.202/107.682 → 67.384/**79.941** | 88.668/93.951 → 56.604/**64.852** | 101.948/138.801 → 79.198/**83.051** | 97.448/104.381 → 110.395/**132.605** |
| postToolUseFailure | 73.815/78.033 → 59.976/**64.780** | 80.646/84.807 → 62.154/**71.779** | 80.213/83.349 → 94.573/**98.481** | 81.762/86.720 → 95.063/**102.528** |
| afterShellExecution | 59.979/61.478 → 44.085/44.977 | 59.951/63.154 → 45.558/47.877 | 69.322/69.635 → 63.228/**74.607** | 69.510/71.278 → 70.155/**73.579** |
| subagentStart | 67.639/68.728 → 48.592/52.537 | 65.383/67.023 → 43.375/44.380 | 74.406/76.654 → 89.750/**91.835** | 72.474/73.195 → 64.731/**71.858** |
| subagentStop | 64.510/65.788 → 44.891/49.295 | 60.330/60.876 → 41.961/43.639 | 67.918/72.216 → 70.486/**74.781** | 68.519/70.094 → 72.506/**79.207** |

### Antigravity

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| PreToolUse run_command | 64.316/66.029 → 59.192/**65.787** | 67.522/70.471 → 58.863/**60.498** | 69.646/73.423 → 95.732/**98.521** | 70.698/71.935 → 95.284/**104.965** |
| SessionStart | 41.313/44.115 → 44.044/48.151 | 40.612/43.489 → 42.000/43.967 | 45.497/45.810 → 65.539/**68.139** | 44.464/45.351 → 69.901/**72.251** |
| PreInvocation | 41.817/42.071 → 44.071/44.647 | 41.700/42.337 → 44.324/46.682 | 45.145/47.803 → 61.772/**67.828** | 47.470/48.894 → 63.879/**73.473** |
| Stop | 60.854/76.010 → 57.994/**66.019** | 66.258/73.501 → 55.976/**68.425** | 61.955/70.093 → 65.509/**68.819** | 73.546/103.598 → 69.330/**74.518** |

## Host-asynchronous commands

### Claude

| Hook | Small warm | Small cold | Large warm | Large cold |
|---|---:|---:|---:|---:|
| PreToolUse Agent | 106.876/112.487 → 78.219/**86.517** | 696.707/725.659 → 776.732/**832.902** | 126.380/141.505 → 106.075/**110.077** | 1832.246/2126.673 → 1000.846/**1058.109** |
| PreToolUse Task | 117.881/150.356 → 78.017/**85.508** | 793.263/835.761 → 769.701/**771.862** | 138.601/148.381 → 101.922/**104.560** | 1744.470/1813.503 → 931.979/**963.323** |
| PreCompact | 146.948/155.507 → 131.831/**140.360** | 781.216/791.431 → 740.606/**745.116** | 958.789/968.231 → 192.646/**204.251** | 1546.757/1604.152 → 894.629/**942.530** |
