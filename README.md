# 固定块写回缓存

存储调用方用 `BlockFile(path, page_size=N)` 打开已建的本地块文件，
以从零开始的页号访问恰好 N 字节。 `Buffer(blocks, capacity=M)` 保留最近
使用的 M 页；写入立即对缓存读者可见，普通模式下脏页在淘汰或 `flush()` 时
直接写回。淘汰写失败不会丢弃缓存页；`flush()` 全部写回后同步文件，包括之前
淘汰的页。

自制的三页文件演示了 LRU 和脏页刷盘后的真实字节：

Python 3.9+，仅标准库。从仓库根目录运行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-index -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -m unittest -v
.venv/bin/python demo.py
```

依次输出 `cached: aaaabbbbcccc`、`evicted: aaaaBBBBcccc`、
`reopened: AAAABBBBcccc`。运行环境需提供 POSIX `pread/pwrite`。
独占单进程使用，不允许同时有其他句柄写入或调整文件大小。
关闭底层文件不会隐式刷新缓存；调用方必须显式 `flush()`。
普通 `Buffer(backing, capacity=...)` 仍保持原有直接写回行为，不承诺多页原子性
或崩溃恢复。下文的 `Buffer.open_recoverable(...)` 另行提供可恢复批次。

## 多卷共享页缓存

`cache.BufferPool(backings, capacity=..., floors=...)` 让同一进程的多个本地块卷
共用一份页容量，同时为每卷保留不可被别卷淘汰的页数：

```python
from blocks import BlockFile
from cache import BufferPool

with BlockFile("a.img", page_size=4096) as a, \
     BlockFile("b.img", page_size=4096) as b:
    pool = BufferPool(
        {"a": a, "b": b},
        capacity=64,
        floors={"a": 8, "b": 0},   # 合计不得超过 capacity
    )
    pa, pb = pool.volume("a"), pool.volume("b")
    pa.write(0, page0)          # 同卷所有访问对象立即可见
    pb.read(0)                   # 不同卷的同号页互不串用
    pa.flush()                   # 只写回并同步 a

    pool.set_floors({"a": 0, "b": 8})   # 整体替换，无预取/驱逐/刷盘
```

- `backings` 是「非空卷名 → 已打开的 `BlockFile`」映射。各卷可页数不同、页长
  不同；池只借用文件，不关闭它们。`volume(name)` 每次返回新的访问对象，但同一
  卷的内容和全池使用顺序都是共享的。命中读与成功写入更新全池 LRU；单卷
  `flush()` 与 `set_floors()` 不改变顺序。
- `capacity` 是全池驻留页上限，不是每卷一份。缓存元数据只针对当前驻留页，
  不预建全盘索引；除调用方、底层单页 I/O 与驻留页外，最多再用两个页长的临时
  内容。
- `floors[name]` 是必须为非 bool 的非负整数，合计不得超过 `capacity`；每个卷
  都必须给出。保留额只保护**已经驻留**的页，不预先占用容量。`set_floors()`
  先整体校验再生效，非法配置不会部分应用。

### 满池准入

未满时直接准入。满池时，只有「驻留页数高于自身保留额」的其他卷才可以出借页；
请求卷在已达到自身保留额时也可替换自己的页，但不得靠替换自己来凭空收回容量。
可在「干净页」和「脏页」中各自按最久未使用选择，两类之间不规定优先级。没有
任何合格页时抛 `cache.PoolPressureError`，不访问设备、不改变缓存与顺序。
一次未命中至多尝试一次脏页写回：有合格干净页时不会因别卷写回故障而拒绝准入。

脏页只有在完整写回成功后才被淘汰。写回部分失败时，该页的完整最新值和脏状态
仍留在原卷缓存中（不降格为读盘，也不改变其使用顺序），底层文件已发生的部分
写入不回滚；若仍无合格干净页，则抛 `cache.PoolWritebackError`，其 `volume`、
`page` 和 `oserror` 属性给出失败卷名、页号和原始 `OSError`。失败或拒绝的准入
不会安装请求页，也不改变任何驻留关系或使用次序。未命中读自身的读取失败直接
作为读错误报告，不留下任何淘汰或写回。

### 单卷持久化

`PoolVolume.flush()` 只写回该卷驻留的脏页，然后同步该卷文件（即使此刻该卷没有
脏页也一样同步）。它不触碰其他卷的脏页、错误或同步；单卷刷盘不承诺多页原子性，
写回失败的页保留完整缓存值供重试。此前由其他卷触发淘汰而已被接受的写入，也会
在这次该卷 `flush()` 的同步范围之内。原有 `Buffer` 与 `BlockFile` 的接口和行为
不变；池不负责关闭底层文件，也不与导出、可恢复批次、溢写区或在线换盘组合使用。

`test_pool.py` 用标准库临时文件和确定性半页写故障覆盖三类验收：同一笔准入可能
写回脏页或牺牲干净页、可收回容量由保留额决定而非写回是否成功、单卷刷盘不受
别卷故障影响；关键分支会简短打印实际牺牲者/写回卷、拒绝原因与实读字节。

## 固定块在线换盘

`mirror.ReplacementFile` 把两块已经存在、等长且对齐的块文件包成普通 Buffer
后端。运维拿到同样大小但内容不可信的替换盘后，应用可以继续通过同一个
`Buffer` 读写，同时小步补齐新盘：

```python
from cache import Buffer
from mirror import ReplacementFile, ReplacementNotReadyError

with ReplacementFile(
    "primary.img", "replacement.img", page_size=4096
) as backing:
    buf = Buffer(backing, capacity=64)

    # 应用继续 buf.read()/write()；维护调用与前台调用串行交替。
    # 遇到 OSError 时先排障，再原样调用 rebuild() 续跑。
    while backing.remaining:
        backing.rebuild(64)       # limit：1–1024 的非 bool 整数

    try:
        backing.promote()             # remaining 非零时抛 ReplacementNotReadyError
    except ReplacementNotReadyError:
        ...

    # promote 成功后，原 buf 中仍脏驻留的页仍是最新逻辑值；
    # 后续 buf.flush()/read()/write() 只访问新盘。
    buf.flush()
```

构造参数是两个不同的已存在文件路径（硬链接/inode 相同也会拒绝）和仅限
1–4096 的 `page_size`。两块文件都用现有 `BlockFile` 做完整页 I/O，因此保留
`pages`、`page_size`、`check/read/write/sync` 约定；页数支持 0–262144。
打开时只 `fstat` 检查身份、长度、对齐和几何，不读写任何页内容。由于替换盘
内容不可信，进程内元数据最初把每一页都标记为“新盘不可供读”，即使其字节恰好
与旧盘相同也不例外。

### 补齐、回退读与前台写回

- `remaining` 是新盘尚缺少完整当前版本的页数。
- `rebuild(limit)` 按页号从小到大处理这些页，`limit` 必须是 1–1024 的精确
  `int`（布尔值会被拒绝）。每次成功补齐一页最多进行一次完整页读和一次完整页
  写；`BlockFile` 对短读/短写的续读续写仍算同一页。已追齐的页不会重做。
  遇到第一个 `OSError` 立即停止并抛出：此前成功页有效，失败页仍未追齐，故障
  解除后可继续调用。
- 补齐状态只针对后端已经成功写到旧盘的完整页；仍留在 Buffer 中的脏页不算
  后端版本。`rebuild()` 不持有 Buffer 引用，因此不会触发缓存刷盘或改变 LRU。
- 提升前读仍优先访问旧盘。只有旧盘读抛 `OSError`、且该页在本进程中已有完整
  当前版本写到新盘时，才回退读新盘。初始原始字节、过时完整页和半写入页都没有
  当前标记，绝不会成为回退结果。Buffer 命中时根本不进入后端读。
- 前台淘汰和 `Buffer.flush()` 仍先把完整页写旧盘。旧盘写成功后，后端最多对
  新盘同一页附带一次尝试写；不会搭车补其他页。新盘写的 `OSError` 不会使已经
  完成的旧盘写回报为前台失败，但会清除该页的当前标记、把它重新计入
  `remaining`，并禁止回退读。
- 提升前 `ReplacementFile.sync()`（也就是普通 `Buffer.flush()` 末尾的同步）
  只同步旧盘；其成功表示旧盘已同步，不表示新盘已追齐。新盘附带写不做逐页
  fsync。旧盘写或同步错误仍按原异常抛出，不会报成功。

### 提升与失败边界

`promote()` 在 `remaining != 0` 时抛 `ReplacementNotReadyError`（`RuntimeError`
子类），此前不写页、不同步、不切换。积压为零时也不会替调用方刷 Buffer 或补页；
它只先 `fsync` 新盘。新盘同步失败时原样抛 `OSError`，状态仍是旧盘为主，同一会话
可重试。新盘同步成功后才切换：之后的 `read/write/sync` 只走新盘，并关闭旧端
描述符；原 Buffer 中尚未淘汰的脏页继续保持最新逻辑值，之后的 `flush()` 只把
它们写到新盘。重复成功的 `promote()` 无 I/O；切换后 `remaining` 为零，合法的
`rebuild(limit)` 是空操作。关闭 `ReplacementFile` 是幂等的，只关闭两端
`BlockFile`，不隐式同步或刷盘。

该保证仅限换盘期间的同一进程：不持久化补齐位图，不支持异常重启后继续换盘，不
识别静默损坏，也不保证旧盘写/同步故障后还能继续本次换盘会话。实现不使用第三个
数据文件，不映射或预读整盘；除 Buffer、`BlockFile` 的单页 I/O 和调用方数据外，
每次只搬运一个页长的数据，并使用与页数成比例的内存元数据记录当前性和顺序。

`test_mirror.py` 全部使用标准库 `TemporaryDirectory` 中的真实文件，并用确定性
monkey patch/半页 `pwrite` 注入故障，覆盖题目中的三个验收场景、硬链接/几何
拒绝、额度边界、短 I/O 续写、同步失败重试和提升后仅访问新盘。

## 常驻三数据片 + 一 XOR 校验片

`parity.ParityFile` 把四个已经存在、等长且对齐的块文件作为一个常驻条带阵列
包成普通 Buffer 后端，既不是主盘/替换盘，也不需要换盘。它在单片写坏后仍接受
完整的新值、隔离写坏的片，并允许运维按条带原位恢复冗余：

```python
from cache import Buffer
from parity import ParityFile

with ParityFile(
    ["data0.img", "data1.img", "data2.img", "parity.img"],
    page_size=4096,
) as backing:
    buf = Buffer(backing, capacity=64)
    buf.write(0, page0)        # 普通 Buffer 用法不变
    buf.flush()                # 写回并同步四个成员

    backing.degraded(0)        # 无 I/O；健康返回 None，否则返回失资格成员号
    if backing.degraded(0) is not None:
        backing.repair(0)      # 维护方原位恢复这一条带
```

### 初始文件格式与打开

四个路径按输入顺序给出：前 3 个依次是数据成员 0–2，第 4 个是校验成员 3。
每成员页数相同（1–262144），页长 1–4096 字节；四个路径必须是不同的已存在
文件（硬链接/inode 相同会被拒绝），且每个文件由 `BlockFile` 打开并检查对齐。
逻辑页 `3*s+i` 对应数据成员 `i`（0–2）的物理页 `s`；校验成员编号 3 的物理页
`s` 是同一 `s` 条带三个完整逻辑页的逐字节异或：

```python
parity_page[s] = data0[s] ^ data1[s] ^ data2[s]
```

初始文件必须由调用方按上述关系预先写好；打开时只校验参数、几何（各成员页数
一致且非零）、身份与对齐，**不读片、不重算、不格式化**，也不会创建任何文件。
后端支持 Buffer 约定的 `pages`（逻辑页总数，等于 `3*条带数`）、`page_size`、
`check/read/write/sync`，另外提供 `degraded(stripe)` 与 `repair(stripe)`；
条带号是整数成员页号，布尔值和越界值都被拒绝。

### 写回、降级与读

- 健康条带的单页写回优先用两次成员读求新校验：读目标数据页旧值 `old` 与旧
  校验页 `p`，新校验为 `p ^ old ^ new`。若其中任一次读报 `OSError`，改用「新
  页与另外两个健康数据页」的异或（仍是最多 4 次成员读，且同一成员页不重试）。
  无读错误时最多 2 次读；只有目标数据片和同条带校验片会被写，每片至多尝试写
  一次，绝不改写别的片或其他条带。求不出正确新值时在写任何片之前报 `OSError`。
- 条带内一片失资格（写报 `OSError`，可能已半写）后，该片对整盘隔离：普通读写
  既不读它也不写它，绝不返回半页、旧版本或零填充。其余三片足以读出最新整页。
  如果目标数据片失资格，它的逻辑值改由校验片承载；如果另一数据片失资格，更新
  仍先写目标片再写校验片，失资格片的值由校验片间接保留，之后 `repair` 能精确
  重建。
- 单片写报 `OSError`、另一片完整写入时，这次后端写回仍成功，报错的片立即失
  格。校验片半写时目标数据片保留完整新值，校验片失资格；此时普通写回只写目标
  数据片，不碰校验片。健康条带只有一次成员读报错而写入正常时，写回照常成功。
  同一条带在同一次写回里两个成员都写失败、或在已失格条带上再遇成员写失败，
  属于题目不承诺的故障，绝不报成功，后续对该条带的读写也明确报 `OSError`。
- 普通 `Buffer.flush()` 末尾的 `sync()` 会同步全部四个成员（包括此前由淘汰
  产生、已早于本次 `flush()` 写入的页）；任一同步报错都抛给调用方。这不是跨页
  原子批次。
- 读报错不是内容被改坏的证据，不据此永久取消资格。某片读报 `OSError` 时，只
  要用同条带其余三个有效片能凑齐，就恢复完整页；凑不齐（缺证据）则明确报
  `OSError`。目标片已失资格时不读它，一律用其他有效片恢复。

### 修复

`repair(stripe)` 只针对一条带：健康时无 I/O 返回 `False`；否则用其余三个有效
片重建当前缺失片（数据片或校验片），仅对该片尝试一次完整页写入，并在该成员
同步成功后恢复资格、返回 `True`。读取、修复写入或同步报错都抛 `OSError`，该片
仍不可读写、允许重试。修复写入的是后端**已接受的值**，不要求先刷出仍留在
Buffer 的脏页；它不重建整盘、不更换成员、不改动其它条带。

`close()`（以及 with 退出）只关闭四个 `BlockFile`，不隐式刷盘。单进程独占、
调用串行交替、文件不受外部修改；不检测静默损坏，不恢复进程中断的写入，也不在
跨重开时保留失资格记录。不使用额外数据文件、映射或全盘读；每次调用只使用常数
个页长的工作缓冲，另按条带留少量内存元数据。

`test_parity.py` 用标准库 `TemporaryDirectory` 中的真实文件和确定性故障注入
（半页 `pwrite`/monkey patch）验收三类场景：健康写回的实际读成员与写在 2 次读
上限内、目标片半写后 `ABaa` 的实字节与失格、另一数据片读错仍占满 4 次读预算、
所有预读失败时写前明确失败；失格后再次改 `WXYZ`、容量 1 强迫淘汰、修复同步
失败后仍不可用、同条带读错使目标读失败、修好后再施加相同读错直接成功；校验片
半写后目标完整、失格的是校验成员、`repair(0)` 只写并同步校验片。关键分支会
简短打印实际读片、失败或修复后的资格与实读页值。

## 可恢复批次刷盘

需要把数据页和指向它的索引页作为同一批提交时，使用：

```python
with Buffer.open_recoverable(
    "image", page_size=4096, capacity=64
) as buf:
    buf.write(data_page, data)
    buf.write(index_page, index)
    # 容量不足时，脏页可能已被 LRU 淘汰；读回仍是本批最新完整页。
    buf.flush()  # 成功返回时，整批新页已写入并 fsync 数据文件。
# 退出 with 不会自动 flush；未提交批次在下次 recoverable 打开时撤销。
```

`open_recoverable` 是类方法并返回同一个 `Buffer` 读写接口；返回对象本身也是
上下文管理器。它只打开已存在、大小固定的块文件，在返回前完成必要恢复。支持
0–262144 页、页长 1–4096、容量 1–1024。旧的 `BlockFile(path, page_size=...)`
和 `Buffer(backing, capacity=...)` 参数范围与行为不变。

### 存储文件和提交协议

若数据文件路径是 `image`，恢复信息放在同目录的普通文件 `image.recover`
（即直接在路径字符串后追加 `.recover`）。恢复文件包含两份带校验和/世代号的
超级块，以及每个本批涉及页面对应的一个可复用定长槽：槽头记录页号和 CRC，
槽后是完整页镜像。

- 前台脏页被 LRU 淘汰时，新页写入该页对应的恢复槽，而不是先写数据文件；
  因此淘汰仍然不是提交。
- 同一页在同一批中反复改写、反复淘汰时，始终覆盖同一个槽，恢复文件不随
  覆盖次数增长。额外空间和索引只随该批不同页数 `D` 增长，打开/恢复只读取
  超级块和这 `D` 个槽，不扫描整个数据文件，也不建立全盘页表。
- `flush()` 先把仍在缓存中的脏页写入恢复槽，fsync 恢复文件，再发布稳定的
  `COMMITTED` 超级块。此标记之前崩溃，数据文件尚未被本协议改写，重开丢弃
  恢复槽，得到整批旧值；此标记之后恢复方向固定为 redo 新值，恢复过程中再次
  被杀也只会重复幂等的整页重写，不会改变方向。
- 所有槽中的新页写入数据文件并 fsync 后，才发布空超级块并让 `flush()` 成功
  返回。随后的下一批从槽 0 开始复用此前分配的空间。成功提交或恢复完成后的
  旧逻辑页不会继续占用下一批索引。

这不是整镜像复制：缓存容量、在线导出保留的旧页版本和调用方自己的缓冲区之外，
提交/恢复每次只处理常数个页长缓冲。

### I/O 故障后的状态

恢复模式中，前台写回、提交路径或恢复槽的 I/O 失败会把已经交给调用方的
`Buffer` 置为不可继续使用的状态。之后的 `read()`、`write()`、`flush()`、
`begin_export()` 和已有导出句柄的 `next()` 都会抛出
`cache.RecoverableBufferError`（它同时是 `RuntimeError`、`ValueError` 和
`OSError`）；应调用 `buf.close()`，再重新 `Buffer.open_recoverable(...)`
完成恢复。`close()` 幂等且不会隐式提交。

以下操作没有发生状态修改，仍按原语义重试，不会触发“必须重开”：

- 不涉及写回的普通 `read()` 失败；
- 在线导出句柄取页时的底层读取失败；
- `ExportPressureError` 额度拒绝，包括被拒绝的整次 `flush()`。

### 与在线导出一起使用

恢复模式支持原来的 `begin_export(extra_pages=N)`。其起点 `flush()` 会真正
提交当时的待写批次并同步，然后导出该提交点的顺序镜像。导出期间的额度规则
不变：未消费页第一次脏淘汰或刷盘写回时仍占用一个额外旧页版本槽；即使新页
实际写到了 `path.recover`，也不能绕过 `extra_pages`。推进导出游标并消费对应
页后，保护槽按原规则释放。导出句柄只保障当前存活进程中的旧镜像，不会在重开
后恢复。

### 故障范围

该模式要求 POSIX 本地文件系统、单进程独占访问和固定大小文件；不识别路径别名、
并发写入或外部修改。测试覆盖进程被 `os._exit()` 立即杀死、确定性半页
`pwrite` 注入、恢复 redo 途中再次中断，以及确定性 `fsync` 失败。这里不模拟
整机断电后的磁盘损坏或文件系统校验和失效。

## 在线导出固定点镜像

`Buffer.begin_export(*, extra_pages)` 会先执行与 `flush()` 相同的脏页写回和
底层同步；成功后返回顺序迭代句柄，用 `next()` 或 `for` 按页号取得
`(page, data)`。导出的是开始时那个已同步固定点，不会预先扫描或复制整个文件：

```python
export = buf.begin_export(extra_pages=4)
try:
    for page, data in export:
        ...  # 按 page 递增消费；产出后该页立即解除导出保护
finally:
    export.close()  # 幂等；读完或放弃剩余页后都可调用
```

导出期间，前台仍调用同一个 `Buffer.read()`、`write()` 和 `flush()`。
当某个尚未被导出消费的页第一次要写回原文件时，Buffer 会先把固定点旧页保存在
一个额外页版本中。`extra_pages` 限制可同时保留的这种旧页数量（0–128）。

如果额外额度不足，需要淘汰的 `read()`/`write()` 或整次 `flush()` 会抛出
`cache.ExportPressureError`（它是 `RuntimeError` 的子类）。拒绝淘汰时不会改动
缓存、脏状态和 LRU 顺序，也不会写数据文件；`flush()` 会在任何写入或同步前
检查整次刷盘所需额度。调用方可以顺序消费导出页以释放对应额度，也可以调用
`export.close()` 放弃导出并释放全部额外额度，然后原样重试刚才的前台操作：

```python
try:
    buf.read(7)
except cache.ExportPressureError:
    export.close()       # 释放所有导出旧页额度，不做 I/O
    buf.read(7)          # 缓存状态未被拒绝操作改变，可以重试
```

在线导出的参数边界为：文件最多 262144 页、页长 1–4096 字节、Buffer 容量最多
1024 页、`extra_pages` 为不含布尔值的 0–128 整数。越界会在开始刷盘前抛出
`ValueError`；不使用导出时，原有 Buffer 几何和容量行为不变。

可复现的标准库测试包括原有 LRU/重开场景、导出游标释放额度、整次刷盘额度
预检、部分写失败后的双版本保留和重试，以及 `test_recoverable.py` 中的子进程
崩溃/故障注入验收。测试运行时会简短打印额度拒绝与放行分支，以及重开后的实读
页值：

```sh
python3 -m unittest -v
```

## 临时溢写区：段与直接读租约

`extents.SpillArea` 在已存在的定长块文件和普通 `Buffer` 之上，提供一层仅
存在于本进程内的临时溢写区：查询算子的生产端逐页把中间结果追加进逻辑段，
另一段处理代码可以借出物理连续区间，拿只读文件描述符直接读盘，不必经过
Buffer。段表、空闲范围、租约和已写页标记全部是内存元数据，**新段只在本次
溢写区打开期间有效**；重开文件后不保留任何段，也不做外部写入检测。同一文件
仍由单进程独占、调用串行交替；不要求同一文件同时跑溢写区和在线导出或可
恢复模式。原有的 `BlockFile` 和 `Buffer` 接口行为不变。

### 接口与用例

```python
from blocks import BlockFile
from cache import Buffer
from extents import SpillArea

with BlockFile("image", page_size=4096) as disk:
    buffer = Buffer(disk, capacity=64)
    with SpillArea(buffer, "image") as area:
        seg = area.allocate(8)          # 从低页号起首个能装下的连续空闲区间
        area.write(seg, 0, page0)       # 段内偏移从 0 开始，整页写入
        assert area.read(seg, 1) == b"\0" * 4096  # 未写页逻辑读返回全零页

        area.resize(seg, 12)            # 就地增长，或在扩容窗口内迁移一次

        lease = area.lend(seg, 0, 2)    # 仅可借出已逐页写入的非空子区间
        os.pread(area.read_only_fd, 4096 * lease.page_count,
                 lease.start_page * 4096)          # 绕过 Buffer 直接读盘
        lease.release()                 # 幂等；只解除这一份租约
        area.free(seg)                  # 有活跃租约时拒绝释放
```

- `allocate(page_count)`：按 first-fit 从低页号取第一个足够大的空闲区间，
  返回稳定的 `SegmentHandle`；段在扩容迁移后句柄不变，`free` 后句柄立即
  失效，即使同一物理范围被重新分配，旧句柄的读写也会被拒绝。
- `read(handle, offset)` / `write(handle, offset, data)`：按段内偏移读写
  整页。已写页走原 `Buffer`；新分配或新扩出的页在首次成功写入前，逻辑读取
  一律返回全零页，读不到原占用者留下的盘面字节。写入仍要求恰好一页 `bytes`。
- `resize(handle, new_length)`：只允许增长。请求当前长度是无 I/O 空操作；
  尾部相邻页空闲且足够时就地扩展，否则按下面的扩容窗口规划一次迁移。
- `lend(handle, offset, length)`：借出段内已全部写入的连续子区间，返回
  `ReadLease(start_page, page_count)`。授予前先完成所需脏页写回并 `fsync`；
  调用方随后可用 `area.read_only_fd`（以 `O_RDONLY` 打开同一文件）按物理
  起始页直接 `pread` 实际字节，`lease.read_page(i)` 也封装了这一直读路径。
  授予失败不产生任何租约。`release()` 幂等。
- `free(handle)`：回收整段物理页并丢弃 Buffer 中对应缓存项，使后续占用者
  不会被陈旧的 LRU 写回覆盖；段上仍有活跃租约时拒绝。

### 扩容窗口

一次扩容必须让新长度仍落在一个连续物理区间内，其他段长度不变，且至多改变
一个已分配段的物理起点；持有活跃读租约的段不得改变起点。需要迁移时，迁入的
完整区间（若迁移的是申请扩容的段，按新长度计）必须位于本次调用开始时就空闲
的页内，最终所有段两两不重叠；不允许覆盖旧段或占用第二个迁移名额。规划只是
内存元数据计算：

- 窗口约束下找不到合法布局时，抛 `NoSpaceError`，不改段表、租约或写入状态，
  也不写盘或同步，调用方可在释放租约等条件变化后原样重试。
- 找到布局且没有 I/O 错误时必须完成扩容。迁移的是原段已写页的最新逻辑值，
  包括只存在于 Buffer、尚未落盘的写入；未写过的偏移迁移后仍是未写，不会
  因移动变为可借读。迁移目标的全部已写页写回并同步后，才公布新布局并回收
  旧范围，绝不先发布一个暂不可读的映射。
- 迁移 I/O 失败时把错误抛给调用方：所有原段映射、长度、租约和已接受的逻辑
  内容仍可用，尚有租约的原区间仍可直接读；原本空闲的物理字节不保证复原，
  I/O 恢复后可重试。
- 除原 Buffer、底层单页 I/O 和调用方数据外，迁移过程至多额外保留一个页长
  的内容（逐页搬迁）；不使用额外数据文件、整段内存副本或整文件读取。

### 租约有效期与写入限制

租约只在 `release()`（或溢写区关闭）之前有效，且只保障当前存活进程：

- 租约内的物理地址和字节在租约存活期间保持不变，段的其他部分仍可继续写入
  或就地增长；与活跃租约重叠的逻辑写入、释放仍有租约的段都会被明确拒绝。
- 允许多个读租约（可重叠）。归还一个租约是幂等的，不会解除其他租约仍覆盖
  页的保护；只有覆盖某页的最后一份租约归还后，该页才重新可写。
- 只能借出已经逐页写入的非空子区间；未写页、越界或零长度请求在任何写回
  之前就被拒绝。

### 错误类型

全部拒绝都派生自 `extents.ExtentError`（也是 `ValueError`）：

| 异常 | 触发场景 |
| --- | --- |
| `NoSpaceError` | 没有足够大的连续空闲区间，或扩容窗口内找不到合法布局 |
| `LeaseError` | 借出未写/空子区间、写或释放与活跃租约冲突、使用已归还租约直读 |
| `ExtentBoundsError` | 越界偏移、非正长度、非整页写入、缩小段等非法参数 |
| `InvalidHandleError` | 句柄不属于本溢写区、对应段已释放，或溢写区已关闭 |

底层 I/O 错误（`OSError`）按原样抛给调用方；规划阶段的拒绝不产生任何 I/O。
溢写区的验收在 `test_extents.py` 中，全部使用标准库在临时文件上运行，包括
九页文件的两种租约落点与无 I/O 拒绝、碎片化单页洞的真实物理安置限制、
容量 1 下的真实淘汰与确定性迁移同步故障注入及重试、重叠租约的独立归还，
以及释放后旧句柄失效和新段零值。
