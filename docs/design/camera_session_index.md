# セッション索引（JSON）の生成

## 1. 位置づけ

本書は、カメラ基盤の設計（カメラ基盤の設計メモ §2.5）のうち、カメラ蓄積の
JSON 索引の生成を定めるものである。カメラ基盤の段階0（形式の固定のみ）の
作業 C-5 に対応する。

- 実装は `script/camera_session_index.py`。蓄積ルートを走査してセッション
  meta（C-2 の形式）を集める読み取り専用の索引であり、sim 側の
  `index_runs.py`（robots-unity-sim）と同じ形にする。これにより、学習・
  評価側からはセッションを run と並べて引ける。
- 索引は蓄積の外に置き、再生成可能とする（索引自体を正にしない）。蓄積側
  へは一切書き込まない。
- 索引の入力はセッション meta であり、C-4 の後付け生成
  （`docs/design/camera_session_backfill.md`）の生成物がそのまま入力になる。
- 合否の物差し（合格線）は本書では設けない。確認は形式の整合確認
  （meta から索引が生成でき、セッションを引けること）に限る。
- 関連文書：カメラ基盤の設計メモ §2.5、セッション meta の形式（C-2、
  `docs/design/camera_sessions.md`）、セッション meta の後付け生成
  （C-4、`docs/design/camera_session_backfill.md`）。

## 2. 索引の形

索引は JSON 文書とし、最上位は次の形とする（`index_runs.py` の run 索引と
同じ骨格）。

| キー | 意味 |
|---|---|
| `format` | `camera-session-index`（固定） |
| `version` | 索引形式の版。初版は 1 |
| `roots` | 走査したルート（引数の並びのまま） |
| `sessions` | セッションのエントリのリスト。`started_at` の昇順（無いものは末尾）、同順では `session_id` の昇順 |

各エントリは、meta から次を抜き出して持つ。meta の全項目の写しではなく、
セッションを引くための要約である（項目の定義は C-2 §4）。

| キー | 内容 |
|---|---|
| `session_id` | セッション識別子。meta に無い場合はディレクトリ名で代替する |
| `format_version` | meta の形式の版 |
| `status` | `open`／`closed` |
| `camera.device_id` | 個体識別子 |
| `camera.profile` | `{model, unit, resolved_hash}`。個体プロファイルが無い蓄積では null |
| `adapter` | 取り込み経路（アダプタ種別） |
| `started_at`／`ended_at` | セッションの開始・終了時刻 |
| `clock` | `{clock_source, time_class, capture_time_estimated}`（時刻の出所と類別の要約） |
| `frames` | `{count_stored, count_expected, first_captured_at, last_captured_at, missing_count}`。`missing_count` は meta の `frames.missing.count` の要約で、欠損の評価ができていない場合は null |
| `path` | ルートからの相対パス（meta のあるディレクトリ） |
| `root` | 走査したルート（引数の表記のまま） |
| `missing` | 欠けている必須項目のリスト（§3） |
| `meta_error` | meta が読めなかった場合にだけ持つ、理由の文字列 |

## 3. 欠けている必須項目の洗い出し

記録仕様 v1 が run 索引で「meta 不足」を洗い出すのと同じ考え方で、C-2 §4 の
必須項目のうち値が無いものを `missing` に列挙する。対象は
`format_version`、`session_id`、`status`、`camera.device_id`、`adapter`、
`started_at`、`clock.clock_source`、`clock.time_class`、
`frames.count_stored` とする。

- `camera.profile` は、個体プロファイルが無い蓄積では null が正であるため
  対象に含めない。
- `ended_at` は `open` の間 null が正であるため対象に含めない。
- meta が読めない（無い・壊れている・最上位がオブジェクトでない）場合は、
  エントリ自体は残し、`session_id` をディレクトリ名で代替して
  `meta_error` に理由を残す。索引の生成は止めない。

## 4. 走査の規則

- 引数で与えたルート配下を再帰的に走査し、`meta.json` のあるディレクトリを
  セッションの置き場として集める。標準の置き場は C-2 §2 の
  `sessions/<session_id>/meta.json` だが、走査は置き場の形に依存しない。
- `meta.json` のあるディレクトリの配下には降りない（セッションの内側は
  索引の対象外）。
- シンボリックリンクは辿らない。
- 索引は meta の形式検証（C-2 の `script/camera_session.py`）は行わない。
  形式の不整合は `missing` と `meta_error` の形で表面化させ、検証そのもの
  は C-2 の手段に委ねる。

## 5. 使い方と確認方法

```
python -m script.camera_session_index <蓄積ルート> [<蓄積ルート> ...] [--out <出力ファイル>]
```

`--out` を省略すると標準出力へ書く。セッションは `session_id` で引ける
（例：`jq '.sessions[] | select(.session_id == "...")' index.json`）。

確認は `tests/test_camera_session_index.py` で行う（いずれも形式の整合
確認であり、新しい合格線は作らない）。

- 複数のルートに置いた meta から索引が生成でき、`session_id` でセッション
  を引けること（個体参照・アダプタ・時刻の類別・フレーム範囲が meta と
  一致すること）。
- 欠けている必須項目が `missing` に出ること。読めない meta は
  `meta_error` 付きのエントリになること。
- 並びが `started_at` の昇順であること。同じ入力からは同じ索引が再生成
  できること。
