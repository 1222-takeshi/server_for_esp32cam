# 時刻の統一表現への写像規則

## 1. 位置づけ

本書は、カメラ基盤の設計（カメラ基盤の設計メモ §2.3）の「値＋出所＋
不確かさ」の統一表現へ、現行経路の保存値を写す規則を定めるものである。
カメラ基盤の段階0（形式の固定のみ）の作業 C-3 に対応する。

- 時刻の扱いは経路ごとに異なる（申告値／推定値＋`capture_time_estimated`／
  ping-pong で測れる offset 区間。設計 §1.3）。本書は、その保存値を
  設計 §2.3 の3類（第1類：デバイス時刻が信頼できる／第2類：offset が
  測れる／第3類：推定のみ）へ写す規則を、経路ごとに一意に定める。
- 本書の範囲は、写像規則の定義と、その実装（`script/camera_time.py`）
  までである。既存蓄積からセッション meta を生成する段取り（C-4）と
  索引の生成（C-5）は、本書の写像を前提に組み立てる。
- 合否の物差し（合格線）は本書では設けない。確認は形式の整合確認
  （現行経路の保存値が3類のいずれかへ一意に写ること）に限る。
- 関連文書：カメラ基盤の設計メモ §2.3、セッション meta の形式（C-2、
  `docs/design/camera_sessions.md`）、取り込みの受け口契約（C-6、
  `docs/design/ingest_contract.md`）、高頻度 frame protocol
  （`docs/design/high-rate-frame-protocol.md`）。

## 2. 統一表現の形

フレーム単位の撮影時刻は、次の形で表す（実装は
`script/camera_time.py` の `UnifiedCaptureTime`）。

| 項目 | 意味 |
|---|---|
| `time_class` | 時刻の類別。`device_trusted`（第1類）／`offset_measured`（第2類）／`estimated`（第3類）。C-2 のセッション meta と同じ値 |
| `clock_source` | 撮影時刻の出所となる時計。`device`（デバイスの時計）／`host`（集約ホストの時計） |
| `capture_time_estimated` | 撮影時刻が推定である場合の印。第3類では true、それ以外は false |
| `captured_at` | 点で表せる場合の撮影時刻（第1類・第3類）。第2類では持たない |
| `captured_interval` | 区間で表す場合の撮影時刻 `{low, high}`（第2類）。単一値へ丸めない |
| `arrived_at` | 到着記録。撮影時刻とは別に残す |

全経路に共通する規則は次のとおり。

- **区間で表せる場合は単一値へ丸めない**（設計 §2.3）。区間の中点などを
  点の値として写さない。
- **到着時刻を撮影時刻へ置換しない**（設計 §2.3）。到着記録は
  `arrived_at` として撮影時刻と分けて残す。
- `clock_source` の語彙は、記録仕様 v1 の `clock_source`（記録の時刻が
  どの時計に従うか：`sim`／`replay`／`wall`）と矛盾しない形に寄せる。
  カメラ側の蓄積はすべて実時間（wall）系であり仮想時計は使わないため、
  その範囲の中でデバイス申告かホスト側かを分けて持つ（C-2 §4.4 と同じ）。
- 時刻はすべてタイムゾーン付き ISO 8601（UTC、`Z` 終端）とする
  （C-2 §3 と同じ）。

## 3. スナップショット経路（`POST /upload`）→ 第3類

現行の保存値：`snapshots.captured_at` とサイドカーの `captured_at` は
デバイス申告（ヘッダ `X-Captured-At`、タイムゾーン付き ISO 8601。
欠落・不正は 400 で弾く）をそのまま保存したもの。`snapshots.stored_at`
が到着記録である。

| 統一表現 | 写像 |
|---|---|
| `time_class` | `estimated`（第3類） |
| `clock_source` | `device` |
| `capture_time_estimated` | true |
| `captured_at` | 申告値をそのまま点の値とする |
| `captured_interval` | なし |
| `arrived_at` | `stored_at` |

デバイス時計は起動時の NTP 同期に依存し、サーバ側で申告値の裏付けは
取れないため第3類とする（受け口契約 §3.1）。現行のスナップショットの
サイドカーには `capture_time_estimated` の印は無いが、写像は印の有無に
よらず本節で定める（印は運転モードの保存が使う区別であり、類別の判定は
経路と保存値の出所で決まる）。

## 4. WebSocket バイナリ経路（`/ws/cameras/<camera_id>/upload`）→ 第3類（撮影時刻は不明）

現行の保存値：この経路は撮影時刻情報を運ばず、保存時のホスト時刻を
`captured_at` として保存する（`script/websocket_routes.py`。受け口契約
§3.2・§4 で「到着時刻を撮影時刻へ流用している現行の例外」として
記録済み）。

| 統一表現 | 写像 |
|---|---|
| `time_class` | `estimated`（第3類） |
| `clock_source` | `host` |
| `capture_time_estimated` | true |
| `captured_at` | なし（不明） |
| `captured_interval` | なし |
| `arrived_at` | 保存値の `captured_at`（到着時刻そのもの）。`stored_at` がある蓄積では `stored_at` を優先する |

この経路の保存値の `captured_at` は撮影時刻ではないため、到着記録として
写し、撮影時刻は不明として値を持たない。したがって、この経路の蓄積から
セッション meta（C-2）を生成する際、`frames.first_captured_at`／
`last_captured_at` を保存値の `captured_at` からは作らない（C-4 の前提）。
経路自体へ撮影時刻情報を持たせるか推定の印を付ける形への改修は段階1
以降の扱いであり（受け口契約 §4）、本書では行わない。

（2026-12-04 追記：段階1 S1-3 で、保存時にサイドカーへ推定の印
（`websocket_frame`）を残す改修を行った。本書の写像は変わらない。
印のある新規蓄積は、後付け生成で本節の写像をフレーム単位に適用
できる。印の無い既存蓄積は従来どおりスナップショット経路と判別
できない。）

## 5. 高レート経路（ECF1／ECF2）の受信イベント → 第2類

現行の保存値（受信時のイベント）：フレームヘッダの `captured_us`／
`sent_us` はデバイス単調時計のマイクロ秒。clock ping/pong の往復から
host−device の offset 区間 `[t0−t1, t2−t1]`（t0＝ホストの ping 送信、
t1＝デバイスの受信、t2＝ホストの pong 受信）を測り、`script/frame_protocol.py`
の `ClockSample`（`offset_low_us`／`offset_high_us`）に持つ。sample 寿命は
既定10秒、時計レート誤差の仮定は 200 ppm。

| 統一表現 | 写像 |
|---|---|
| `time_class` | `offset_measured`（第2類） |
| `clock_source` | `host`（統一値はホスト時計上の UTC 区間として表す） |
| `capture_time_estimated` | false |
| `captured_at` | なし |
| `captured_interval` | `{low: 受信時刻 − age_high, high: 受信時刻 − age_low}` |
| `arrived_at` | ホストの受信時刻 |

年齢区間 `[age_low, age_high]` は受信器の正の計算
（`ClockSample.age_bounds_us`：offset 区間に、sample からの経過に対する
レート誤差の余裕を加えたもの）を使い、本書で別の計算は作らない。
区間は区間のまま写し、中点などの単一値へ丸めない。

有効な sample が無い場合（寿命切れ、boot の不一致、確実に未来の撮影
など、`age_bounds_us` が None を返す場合）は、撮影時刻を写像しない
（統一表現を持たない）。その場合も、到着時刻や区間の中点で代用しない
（fail closed）。

## 6. 高レート経路の運転モード保存 → 第3類

現行の保存値：運転モードでは代表フレームだけを受け口契約 §2.2 の形で
保存し、`captured_at` は年齢区間の中点から求めた推定 UTC、サイドカーに
`operating_frame.capture_time_estimated: true` を併記する
（`script/operating_runtime.py`）。

| 統一表現 | 写像 |
|---|---|
| `time_class` | `estimated`（第3類） |
| `clock_source` | `host` |
| `capture_time_estimated` | true |
| `captured_at` | 保存値をそのまま点の値とする（中点推定であることは印で区別する） |
| `captured_interval` | なし |
| `arrived_at` | `stored_at` |

offset 区間そのものは蓄積に残らず、受信時のイベントにのみ残るため
（受け口契約 §4）、蓄積側の保存値からは第2類へ戻せない。受け口契約 §4 が
C-3 の扱いに委ねていた「区間を蓄積側の統一表現へ写すかどうか」は、
本節のとおり「写さない（保存値は第3類として写す）」と定める。第2類の
区間が要る利用では、蓄積ではなく受信時のイベント（§5）を対象にする。

## 7. 第1類の写像（将来経路）

NTP 同期が前提にできる端末（段階1以降の Raspberry Pi・Jetson）では、
デバイスの申告時刻を採用し第1類とする。

| 統一表現 | 写像 |
|---|---|
| `time_class` | `device_trusted`（第1類） |
| `clock_source` | `device` |
| `capture_time_estimated` | false |
| `captured_at` | 申告値をそのまま点の値とする |
| `captured_interval` | なし |
| `arrived_at` | `stored_at` |

同期状態（最終同期時刻または同期間隔）は、フレーム単位の統一表現では
なくセッション meta の `clock.sync`（`method: ntp`）に併記する（C-2 §5）。
現行経路に第1類へ写るものはない。

## 8. 対応表とセッション meta への要約

現行経路の保存値と類別の対応は次のとおりで、各経路の保存値は3類の
いずれかへ一意に写る。

| 現行経路 | 保存値の出所 | 類別 | `clock_source` | 点／区間 |
|---|---|---|---|---|
| スナップショット（`POST /upload`） | デバイス申告（`X-Captured-At`） | 第3類 `estimated` | `device` | 申告値（点） |
| WebSocket バイナリ | 到着時刻を `captured_at` に流用 | 第3類 `estimated` | `host` | なし（到着記録のみ） |
| 高レート受信イベント | offset 区間（ping/pong） | 第2類 `offset_measured` | `host` | offset 区間からの UTC 区間 |
| 高レート運転モード保存 | 区間の中点推定＋推定の印 | 第3類 `estimated` | `host` | 推定値（点） |

セッション meta（C-2）の `clock` は、セッションを構成するフレームの
写像の要約として次のように組み立てる（C-4／C-5 の生成の前提）。

- `clock.time_class` と `clock.clock_source`、`clock.capture_time_estimated`
  は、そのセッションの経路の写像（本書 §3〜§7）からそのまま取る。
- 第2類のセッションでは、`clock.sync` に offset 区間・sample 寿命・
  レート誤差の仮定の要約を持つ（C-2 §5 の `ping_pong` の形）。フレーム
  単位の区間そのものは経路側の記録が正であり、meta へは複製しない。
- 第1類のセッションでは、`clock.sync` に NTP の同期状態を持つ
  （C-2 §5 の `ntp` の形）。
- 第3類のセッションでは `clock.sync` は null とする。

## 9. 確認方法

`tests/test_camera_time.py` で次を確認する（いずれも形式の整合確認
であり、新しい合格線は作らない）。

- スナップショット経路の保存値が、申告値を点の値として第3類へ写り、
  到着時刻へ置換されないこと。
- WebSocket バイナリ経路の保存値が、到着記録としてのみ写り、撮影時刻を
  持たないこと。
- 運転モード保存の保存値が、推定の印を持つ第3類へ写ること。
- 高レート経路の受信イベントが、受信器の正の計算と一致する UTC 区間
  として第2類へ写り、単一値へ丸められないこと。有効な sample が無い
  場合は写像されないこと。
- 現行の各経路の保存値が、3類のいずれかへ一意に写ること（§8 の対応表）。
- タイムゾーンなしの時刻は写像の入力として受け付けないこと。
