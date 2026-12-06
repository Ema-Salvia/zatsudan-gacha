# 雑談ガチャ：非公開GitHubへの日付別JSON出力
**導入前の検証パックです。この作業では本番、GitHubの設定・リポジトリ、定期タスク、トークンを一切変更・作成していません。** 実記事の概要はテスト用リポジトリにも入れないでください。非公開であっても、第三者サービスへの保存や分析が配信元の条件に合うかは別途確認が必要です。

## 1. 最初は架空データで、定期タスクの非公開読み取りだけを確認
1. 後日、実施を決めたら **GitHub → New repository → Private** で、この用途専用のテストリポジトリを用意します。既存の公開 `zatsudan-gacha` はそのままにします。
2. 既存の架空2,000件ファイル `articles-2000-pretty.json` を、その非公開リポジトリに **バイトを編集せず一度だけ**コピーします。実記事、D1接続情報、鍵は入れません。
3. GitHubのChatGPT連携設定で、選べる場合は **Only select repositories** でそのテストリポジトリだけを追加します。既に必要なリポジトリの権限は外さないでください。定期タスクを実行する同じChatGPTアカウントでの接続が必要です。
4. まず手動、次に実運用予定の定期タスクと同じ種類の**単発テスト**で、GitHub連携のみを使ってバイト全体を取得・解析します。別の公開ファイルや検索に逃げないでください。期待値：実測2,000件、ID重複0、全11キー、概要あり1,761／null 239、先頭100001／末尾102000。可能ならGit blob SHAも `8afe0760251f9cbf72d4dd31b6ae5264b2fd8a83` と照合します（Gitのblob SHAと、manifestのSHA-256は別）。コピー時に改行を変えた場合は新旧バイトを照合し直します。手動だけ成功する場合は公開に切り替えず、定期側の接続・選択リポジトリを確認します。[GitHub連携の公式案内](https://help.openai.com/en/articles/11145903-connecting-github-to-chatgpt)・[定期タスク](https://help.openai.com/en/articles/10291617-scheduled-tasks-in-chatgpt)
5. 非公開読み取りが通った後、実記事を扱う場合は上記の架空データ用と分けて新しい**非公開の出力専用リポジトリ**を作り、許可する範囲を限定します。定期ニュースの自動配信再開は別判断です。

## 2. D1の鍵を分ける
- Cloudflareでは専用のAPIトークンを作成するとき、**D1 Readだけ、対象アカウントを限定**。有効期限を設定し、必要以上に広い権限なら発行しません。RESTのクエリエンドポイントは `D1 Read` を許可する権限として掲載。公式権限一覧ではアカウント範囲なので、単一DBに限定できる前提にはしません。対象アカウント内の別DBへの範囲が広すぎる場合は運用を止め、安全な別経路を選びます。選択できない場合や403でも、**D1 Writeや管理者キーに切り替えない**でください。[D1 REST仕様](https://developers.cloudflare.com/api/resources/d1/subresources/database/methods/query/)・[Cloudflare権限一覧](https://developers.cloudflare.com/fundamentals/api/reference/permissions/)
- Cloudflareの画面からアカウントIDと `news-archive` のDB IDを控え、出力専用の非公開GitHubリポジトリの **Settings → Secrets and variables → Actions → Secrets** に `CF_ACCOUNT_ID`、`CF_D1_DATABASE_ID`、`CF_D1_READ_TOKEN` として登録。鍵を画面写真、チャット、ソース、コマンド出力、公開ログに貼らない。失効・漏えい時は更新または失効。
- 既存の `COLLECT_SECRET`、Workerのバインディング、Cron、Queueは変更しません。PythonがD1へ送るのはパラメーター化した5種類のSELECTだけです。APIは読み取りをPOSTで受け付けます。書き込み命令は送信しません。D1のアクセストークンは生成ステップだけに渡し、ちゃっぴーには渡しません。

## 3. コード導入と安全な順番
1. ZIPを展開し、**出力専用の非公開リポジトリ**に `export_news.py`、`tests/test_export_news.py`、`.github/workflows/export-news.yml` を、フォルダの構造を保って保存する案です。既存の本番Workerや公開GitHubに配置しません。Windowsで先頭がドットのフォルダが見えにくい場合は、展開したフォルダに `.github/workflows` があることを確認してください。ローカル確認だけならリポジトリ作成・Secrets登録は不要です。
2. Actionsの **Export private news snapshots → Run workflow → probe** は、現在のトークンでD1のSELECTが通るかを確認するだけ。まず架空／テスト用DBで実行し、必要ならEmaの了承後に実際の読み取り設定を確認。書き込み権限の検証のために試しにデータを変更する必要はありません。
3. **dry-run** は収集完了の回を読み、生成内容をメモリーで照合し、記事や鍵を表示せず件数・読み取り行数をログで報告します。**GitHubへ保存しません。** フィード本数が60以外なら、実数を確認して Actions Variables の `EXPECTED_FEEDS` に指定。異常な収集は保存しない設計です。
4. 実記事の取り扱い条件・非公開取得・ローカル／dry-run・無料枠がそろってから、別途承認のうえ `NEWS_EXPORT_ENABLED=true` を登録。初回は **publish** を手動で1回、その後の定期2回を確認します。変数未設定なら定期ジョブは実行されず、手動のpublishも拒否されます。Workflowは毎3時間の **JST 0:12・3:12…21:12**。該当スロットの収集完了を最大90秒待ちます。時刻保証ではなく、遅延・失敗時は前回版を保持し次の正常スロットで追いつきます。収集側は独立したまま。
5. GitHub Actionsの `GITHUB_TOKEN` はテスト時 `contents: read`、公開ジョブだけこのリポジトリ内の `contents: write`。個人用GitHubトークンは不要。既定ブランチへの通常pushで全ファイルを1コミット公開し、強制pushはしません。ポリシーがpushを拒否したら止め、保護を外さずに承認済みの公開方法を検討します。止めるには当該変数をfalseにするかWorkflowを無効化。既に公開した正常スナップショットとD1はそのまま。過去版の復元も独立リポジトリ内の通常revertで、本番DBには触れません。

## 4. 何が生成され、いつ前回版を守るか
- `data/daily/YYYY-MM-DD.json`、`today.json`、`yesterday.json`、`latest.json`（収集完了時点からの直近48時間）、`manifest.json`。記事オブジェクトは元11項目のまま、概要もnullを含め保持。日付はJST、公開時刻不明時だけ収集時刻を採用。該当IDを包みの `date_fallback_article_ids` で示します。日付の終了は翌日0時の手前、latestの収集完了時点は含みます。todayの暦上の期間表示と実際の収集時点は別で、manifestの `snapshot_cutoff_jst` を見ます。
- 収集対象を `rss_collection_cycles` から当該枠で特定し、`collection_runs` の完了・予定本数・成功/失敗合計を照合。成功0、未完了、実測の件数・URL重複やID順が不正、読み取り枠超過、予期しない日時形式、またはファイルが大きすぎる場合は前回版を保持。部分成功はmanifestで明示して出力。**互換性の前提は稼働中のD1スキーマとUTCミリ秒ISO形式。旧データに異なる日時形式があればライブdry-run前後で確認し、発見時は本番を書き換えず設計を見直します。**
- 同じ収集実行IDの二重公開を防止。公開範囲の最大記事IDと収集時刻を固定し、ID順に250件ずつ読み、全件数・範囲・重複を照合。ファイル単位の生バイトSHA-256と記事配列の整列済みSHA-256をmanifestに記録。Git上ではファイルとmanifestは同じコミットで確定。ちゃっぴーも厳密さが必要なときは**manifestの取得時に確認したコミットSHAを指定**して同じ版のデータを読む。Gitの固定パスを別々の時刻に読むと版が混在し得ます。
- 初回は当日を含む直近7日（`BOOTSTRAP_DAYS` を3〜90で設定可能）。その後は最近3日と、新しいIDの遅着記事が指す保存期間内の過去日だけ再計算。90日を超えた日付ファイルは**専用リポジトリの現行出力のみ**整理し、D1やGit履歴からは消さない。古い既存行の内容修正・削除はIDだけでは検出できないため、将来必要なら明示的な再出力手順を追加します。複数SELECTはDBの真の単一トランザクションではなく、収集完了時点と最大IDで挿入を制限する方式。既存行の同時上書きが必要になった場合も設計を見直します。

## 5. 無料枠・安全な運用設定
- 既存収集とは別枠のつもりで設計しても、**D1日次枠はアカウントで共有**。Freeの読み取り500万行／日、書き込み10万行／日。出力ジョブは書き込み0。既定の停止目安は1回15万行×8回で120万行／日、ただしD1から返った実測で止めるので**超えた最後のSELECT分の読み取りは消費済み**。初回と平常時の実測、収集側の使用量を見て採用判断。読み取りが多い場合は初回日数を減らし、課金プランに切り替えず設計を見直す。[D1料金](https://developers.cloudflare.com/d1/platform/pricing/)
- GitHub Freeの非公開Actionsは月12米ドル分の標準実行枠、成果物500 MB。成果物のアップロードは使いません。毎日8回×30日＝約240回。1回5分で強制終了する設計ですが、他のActionsと共有のため、使用量の監視と超過時に止める予算設定を**有効化の前に**確認。料金設定はこのパックでは変更しません。GitHubのスケジュールは混雑で遅延・欠落し得るので、収集履歴・最後の生成時刻を定期ニュース側で確認します。[Actionsの枠](https://docs.github.com/en/billing/reference/product-usage-included)・[スケジュール制約](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)
- 日次0.94 MBを基準に、90日で約85 MB、365日で約344 MBの**現行の日別ファイル**。上記は固定3ファイル・ログ・過去コミットを含みません。Git履歴は削除後も残ります。実データの保存許可・期限によってはGit履歴への保存自体が不適切なので、履歴の取り扱いが決まるまでは公開しません。生成日時だけが変わる日付ファイルは再保存しないものの、latest等の更新は履歴を増やすため実測を継続。自動履歴書換えなし。大きいファイルは1 MB超でContents APIのraw応答が必要な場合があり、このコードでは1ファイル20 MBの安全上限で停止。これはちゃっぴー側の対応保証値ではありません。[GitHub Contents API](https://docs.github.com/en/rest/repos/contents)・[REST上限](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)

## 6. 同梱テストと未確認点
`python3 -m unittest discover -s tests -v`（WindowsでPythonがある場合は `py -3 -m unittest discover -s tests -v`）。SQLiteに本番の関連テーブルと同形のテスト表を作り、510件の分割、日境界、null・概要全文、同じrunの再実行、遅着、失敗時保持、保存期限、D1 HTTP応答の契約を検証します。**本番D1のREST、実トークンの適用範囲、非公開リポジトリの定期タスク接続、GitHub Actionsの実行・課金計測は未実施**。軽量JSONや小分割は予備。


### 【ちゃっぴーに貼る】非公開取得テスト用（実施を決めた後だけ）
GitHub連携で、指定した非公開リポジトリの架空記事JSONを1ファイル丸ごと取得してコードで解析してください。Web検索や公開Raw URLには代替しないでください。リポジトリとパス、確認したコミットまたはblob SHA、articlesの実測件数、一意ID数、重複数、全11項目のキー不一致数、概要が文字列の件数とnull件数、最初と最後のIDを返してください。権限不足の場合は未取得として報告し、宣言countや過去の結果で埋めないでください。
