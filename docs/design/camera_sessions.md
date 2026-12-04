# セッション meta の形式

## 1. 位置づけ

本書は、カメラ基盤の設計（カメラ基盤の設計メモ §2.5）のうち、セッション
meta の形式を定めるものである。カメラ基盤の段階0（形式の固定のみ）の
作業 C-2 に対応する。

- 蓄積の単位は「セッション」（1台のカメラの連続した撮影期間、または1回の
  撮影作業）とし、セッションごとに meta を1つ持つ。meta は、セッション単位
  の不変蓄積と、学習・評価側からセッションを引くための JSON 索引（C-5）の
  土台になる。
- 本書の範囲は、meta の形式（構造・キー・値の範囲・版の管理）と、その検証
  手段までである。既存蓄積から meta を生成する段取り（C-4）、時刻の統一
  表現への写像規則の詳細（C-3）、保持区分（運用の記録／学習用に確定した
  セッション）の meta での区別（設計 §2.7）は、本書の必須項目には含めず、
  拡張の余地として残す（§3 の未知キーの扱い）。
- 合否の物差し（合格線）は本書では設けない。検証は形式の整合確認に限る。

## 2. セッションと識別

- セッションは開始時刻（UTC）＋セッション名で識別し、`session_id` として
  meta に持つ。形は記録仕様 v1 の `run_id` と同じ考え方で、
  `<開始時刻の ISO 8601 基本形式 YYYYMMDDTHHMMSSZ>_<セッション名>` とする。
  セッション名は英数字・`_`・`-` の1〜128文字（個体識別子と同じ文字種。
  パスの部品になるため）。
- meta は JSON 文書とし、ファイル名は `meta.json` とする。標準の置き場は
  集約側の蓄積ルート配下の `sessions/<session_id>/meta.json` とする。
  形式自体は置き場に依存せず、C-4 の後付け生成では既存蓄積を変更せずに
  この置き場へ生成する。索引（C-5）は蓄積ルートを走査して meta を集める
  読み取り専用の生成物であり、索引自体を正にしない（設計 §2.5）。

## 3. 形式の約束

- キーは snake_case。時刻はすべてタイムゾーン付き ISO 8601 で表し、UTC
  （`Z` 終端）を標準とする。
- §4 のキーはすべて必須とし、値が無い場合は null を置く（キーを欠かさ
  ない）。必須キーが欠けた meta は形式不整合として検出する（記録仕様 v1
  が「meta 不足」を洗い出すのと同じ考え方）。
- 未知のキーは読み手が警告して無視する（前方互換）。新しい項目は、版を
  上げずに拡張キーとして足せる。
- 個体識別子（`camera.device_id` と `camera.profile.unit`）は、現行の
  デバイス ID の規則を引き継ぐ。すなわちサーバが `X-Device-Id` に要求する
  文字種と長さ（英数字・`_`・`-`、1〜128文字、`script/validation.py` の
  `is_valid_camera_id`）に一致する文字列とする（C-1 と同じ）。

## 4. 項目

### 4.1 トップレベル

| キー | 型 | 意味 |
|---|---|---|
| `format_version` | 整数 | 本書の形式の版。初版は 1（§8） |
| `session_id` | 文字列 | §2 の識別子。`started_at`（UTC）と一致すること |
| `status` | 文字列 | `open`（進行中）／`closed`（閉じた。§7） |
| `camera` | オブジェクト | カメラ個体参照（§4.2） |
| `adapter` | 文字列 | 取り込み経路（アダプタ種別。§4.3） |
| `started_at` | 文字列 | セッションの開始時刻 |
| `ended_at` | 文字列／null | セッションの終了時刻。`open` の間は null、`closed` では必須 |
| `clock` | オブジェクト | 時計源と時刻の類別（§4.4） |
| `frames` | オブジェクト | フレーム総数と欠損の記録（§4.5） |

### 4.2 camera（カメラ個体参照）

| キー | 型 | 意味 |
|---|---|---|
| `camera.device_id` | 文字列 | 個体識別子（§3） |
| `camera.profile` | オブジェクト／null | 個体プロファイルへの参照。個体プロファイルが無い蓄積（ファイル取り込みで対応するプロファイルが無い場合等）は null |
| `camera.profile.model` | 文字列 | カメラ型式（例: `esp32cam`） |
| `camera.profile.unit` | 文字列 | 個体識別子（プロファイルの `profile.unit`） |
| `camera.profile.resolved_hash` | 文字列 | 個体プロファイルの解決ハッシュ（C-1 の方式＝正規化ダンプの SHA-256 先頭12桁、16進小文字） |

セッションの meta から「どの個体プロファイルの、どの版の較正で撮ったか」を
辿れることが、この参照の目的である（設計 §2.4・§2.5）。解決ハッシュの
算出方式は C-1 に従い、本書では作らない。

### 4.3 adapter（取り込み経路）

設計 §2.2 のアダプタ表に対応する、次のいずれかとする。

| 値 | 経路 |
|---|---|
| `esp32cam_snapshot` | ESP32-CAM スナップショット（既存 `POST /upload`） |
| `esp32cam_high_rate` | ESP32-CAM 高レート（既存 WebSocket 受信器） |
| `esp32cam_websocket` | ESP32-CAM WebSocket バイナリ（既存 `/ws/cameras/<camera_id>/upload`。段階1 S1-3 で追加） |
| `raspberry_pi` | Raspberry Pi 側エージェントからの取り込み |
| `jetson` | Jetson 側からの取り込み |
| `file_import` | ファイル取り込み（スマートフォン撮影・既存データセット等の画像列の登録） |

アダプタの追加は集約コアの形式を変えずに行う（設計 §2.2）。新しい種別を
足す場合は本書の表を更新する。

### 4.4 clock（時計源と時刻の類別）

撮影時刻は単一の値で断定せず、「値＋出所＋不確かさ」で扱う設計 §2.3 の
考え方を、セッション単位の要約として持つ。フレーム単位の時刻そのものは
現行どおり蓄積側（SQLite とサイドカー）が正であり、本節はその出所と
確からしさの類別を記録する。

| キー | 型 | 意味 |
|---|---|---|
| `clock.clock_source` | 文字列 | 撮影時刻の出所となる時計。`device`（デバイスの時計）／`host`（集約ホストの時計） |
| `clock.time_class` | 文字列 | 時刻の類別（§5） |
| `clock.capture_time_estimated` | 真偽 | 撮影時刻が推定である場合の印。第3類では true、それ以外は false（サイドカーの `capture_time_estimated` と同じ印） |
| `clock.sync` | オブジェクト／null | 類別の裏付けとなる同期の材料。第3類では null（§5） |

`clock_source` は、記録仕様 v1 の `clock_source`（記録の時刻がどの時計に
従うか：`sim`／`replay`／`wall`）と矛盾しない語彙に寄せる。カメラ側の蓄積
はすべて実時間（wall）系であり、仮想時計は使わないため、その範囲の中で
デバイス申告かホスト側かを分けて持つ。

### 4.5 frames（フレーム総数と欠損の記録）

| キー | 型 | 意味 |
|---|---|---|
| `frames.count_stored` | 整数 | 保存されたフレーム数（実数） |
| `frames.count_expected` | 整数／null | 期待数。期待撮影間隔などから期待数が定まる場合に持つ。定まらない場合は null |
| `frames.first_captured_at` | 文字列／null | フレーム範囲の始端（撮影時刻）。フレームが0件の場合は null |
| `frames.last_captured_at` | 文字列／null | フレーム範囲の終端（撮影時刻）。同上 |
| `frames.missing` | オブジェクト／null | 欠損の記録（§6）。欠損の評価ができていない場合は null |

フレームの索引は現行の SQLite（snapshots 等）を当面の正とし、セッションの
meta からは `first_captured_at`〜`last_captured_at` の範囲でフレームを
引けるようにする（設計 §2.5）。

## 5. 時刻の類別と sync の形

`clock.time_class` は設計 §2.3 の3類に対応する。

| 類別 | 値 | 前提 | `sync` の形 |
|---|---|---|---|
| 第1類（デバイス時刻が信頼できる） | `device_trusted` | NTP 同期が前提にできる端末（Pi・Jetson） | `{"method": "ntp", "last_synced_at": <時刻／null>, "sync_interval_seconds": <正の数／null>}`。同期状態として、最終同期時刻と同期間隔の少なくとも一方を持つ |
| 第2類（offset が測れる） | `offset_measured` | ping/pong で offset 区間が測れる経路（ESP32-CAM 高レート） | `{"method": "ping_pong", "offset_low_us": <整数 [µs]>, "offset_high_us": <整数 [µs]>, "sample_lifetime_seconds": <正の数／null>, "drift_ppm": <正の数／null>}`。offset はホスト−デバイスの区間 `[offset_low_us, offset_high_us]` で、単一値へ丸めない |
| 第3類（推定のみ） | `estimated` | 申告値の裏付けが取れない経路（スナップショット、運転モードの推定） | null |

- 第2類の現行経路の値は、offset 区間が `script/frame_protocol.py` の
  `offset_low_us`／`offset_high_us`、sample 寿命の既定が10秒、時計レート
  誤差の仮定が 200 ppm である（高レート受信器の設計）。meta の `sync` は
  その要約であり、フレーム単位の clock sample そのものは経路側の記録が正。
- 第3類では、申告値と到着時刻の両方を蓄積側に残し、到着時刻を撮影時刻へ
  置換しない（設計 §2.3）。meta 側は `capture_time_estimated` の印だけを
  持つ。
- 現行経路と類別の対応は次のとおり。スナップショット経路＝第3類、運転
  モード（clock 同期からの UTC 推定、サイドカーに `capture_time_estimated`
  を明記）＝第3類、高レート経路＝第2類、NTP 前提の端末（段階1以降の
  Pi・Jetson）＝第1類。現行経路の保存値から3類への写像規則の詳細は C-3
  で定める。

## 6. 欠損の記録

欠けたフレームは後から埋めず、「欠損があったこと」をセッションの記録に
残す（設計 §2.7）。

- `frames.missing.count`：欠損の総数。欠損が無いことを確認した場合は 0
  （`intervals` は空リスト）。
- `frames.missing.intervals`：欠損の区間のリスト。各要素は
  `{"from": <時刻>, "to": <時刻>, "count": <0以上の整数／null>}` で、
  区間内の欠損数が定まらない場合は `count` を null とする。区間側の
  `count` の合計と `missing.count` の一致は要求しない（区間側の個数が
  不明な場合があるため）。
- `count_expected` が null の場合など、欠損の評価自体ができていない場合は
  `missing` を null とし、「欠損なし」と区別する。
- 欠損はセッション全体を無効にしない。再構成・学習側は欠損込みの入力
  として扱う（設計 §2.7）。

## 7. 閉じたセッションの不変性

- セッションは開始時刻＋セッション名で識別し、記録仕様 v1 の run と
  同じく、閉じたセッション（`status` = `closed`）の meta は追記・上書き
  しない。meta の生成・更新は `open` の間だけ行う。
- この不変性は運用と生成側（C-4）の前提であり、検証手段
  （`script/camera_session.py`）は形式の整合だけを確認し、不変性そのもの
  は強制しない。

## 8. 形式の版の扱い

- 形式の版は `format_version` で持つ（初版は 1）。読み手は、対応する版
  でない meta を受理しない（C-1 の `schema_version` と同じ扱い）。
- 集約コアの形式が変わる場合は全アダプタに影響するため（設計 §2.2）、
  既存キーの意味や値の範囲を変える変更では版を上げる。未知キーとして
  読み手が無視できる追加（§3）は版を上げない。

## 9. 現行蓄積との対応

現行サーバの蓄積（SQLite の snapshots 等とサイドカー）の項目と、本書の
形式の項目の対応は次のとおり。

| 現行の項目 | meta の項目 | 備考 |
|---|---|---|
| `cameras.camera_id`、サイドカーの `device_id`、`X-Device-Id` | `camera.device_id` | 個体識別子は現行の検証規則を引き継ぐ（§3） |
| （現行蓄積には無い） | `camera.profile` | 個体プロファイルの解決ハッシュは C-1 の形式が前提。プロファイルが用意されている蓄積では C-4 の生成時／今後の取り込み時に記録し、用意がなければ null |
| snapshots の `captured_at`（デバイス申告）の最小・最大 | `frames.first_captured_at`／`last_captured_at`、`started_at` の材料 | セッションの区切り自体は現行蓄積には無く、C-4 の生成時に定める |
| snapshots の `stored_at`（到着・保存時刻） | `ended_at` の材料 | 到着時刻を撮影時刻へは置換しない（§5） |
| snapshots の件数（カメラ・期間ごと） | `frames.count_stored` | |
| `cameras.expected_interval_seconds` と撮影間隔 | `frames.count_expected` と欠損の材料 | 期待撮影間隔の正は個体プロファイル側（`operation.expected_interval_seconds`、C-1）。cameras 側は現行の運用値 |
| サイドカーの `capture_time_estimated`（運転モード） | `clock.time_class` = `estimated`、`clock.capture_time_estimated` = true | 第3類（§5） |
| 高レート経路の clock sample（offset 区間、sample 寿命、drift の仮定） | `clock.time_class` = `offset_measured`、`clock.sync` | 第2類（§5） |
| videos 表（動画） | （対象外） | 動画は本形式の対象にしない。動画からのフレーム切り出しを経て取り込む場合は `file_import` のセッションになる |

## 10. 雛形例と確認方法

雛形例は `docs/design/camera_session.example.json` に置く。C-1 の雛形例の
個体（example-01）を使った、スナップショット経路（第3類）の閉じた
セッションの例であり、時刻と件数は形式を示すための例示である。

`tests/test_camera_session.py` で次を確認する（いずれも形式の整合確認
であり、新しい合格線は作らない）。

- 雛形例と、3類それぞれの形の meta が形式どおりに検証できること。
- 必須キーの欠落、未対応の `format_version`、`session_id` と開始時刻の
  不一致、個体識別子と解決ハッシュの形式、開閉と `ended_at` の関係、
  類別と `sync`・`capture_time_estimated` の関係、フレーム数と欠損区間の
  整合が検出できること。
- 現行蓄積の項目（snapshots 行とサイドカーの形）から組み立てた meta が
  形式に合うこと（§9 の対応の確認）。
- 未知のキーは警告に留まり、検証は通ること。
