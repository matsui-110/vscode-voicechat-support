"""読み上げモデルの取得と確認(読み上げサーバーの .venv の Python で動かす)。install.ps1 から呼ばれる。

引数なし  : モデルを版(コミット)を指定して HF_HOME へ取得し、refs/main をその版にする
--verify  : HF_HUB_OFFLINE=1 で、サーバーが使う解決の仕方のままキャッシュだけで見つかることを確かめる

サーバー(irodori_tts)は版を指定せず既定ブランチ(refs/main)で探す。固定した版のコミットを refs/main に
書いておくと、オフライン(HF_HUB_OFFLINE=1)ではこの版のキャッシュが使われる。オンラインだと、サーバーは起動の
たびに main を確認し、進んでいれば新しい版を取りに行く。そのため、配布版の voice/start.py は、インストーラーの
.install/tts-models.done があるとき、サーバーを HF_HUB_OFFLINE=1 で起動する。
"""
import os
import sys
from pathlib import Path

CHECKPOINT = "Aratako/Irodori-TTS-v5-Small-Quantized/int8-weight-only"  # tts-server/server/.env と同じ
MODELS = [
    # (リポジトリ, 版, サーバーが取得するファイルの指定)
    ("Aratako/Irodori-TTS-v5-Small-Quantized", "2863dc44857293adfc90f3a54fb1480f38d6adea",
     ["int8-weight-only/model.safetensors", "int8-weight-only/tokenizer/*", "tokenizer/*"]),
    ("Aratako/Semantic-DACVAE-Japanese-32dim", "2ad9673b0a5e8c81a387e50fe5a83b5d9af97444", ["weights.pth"]),
    ("sony/silentcipher", "a1c4d021905e0dc5b24be5f68db5fc4dba410ee1", None),
]


def fetch():
    from huggingface_hub import snapshot_download

    hub = Path(os.environ["HF_HOME"]) / "hub"
    for repo, rev, patterns in MODELS:
        print(f"取得: {repo} @ {rev[:7]}", flush=True)
        snapshot_download(repo_id=repo, revision=rev, allow_patterns=patterns)
        ref = hub / ("models--" + repo.replace("/", "--")) / "refs" / "main"
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(rev)


def verify():
    os.environ["HF_HUB_OFFLINE"] = "1"
    from huggingface_hub import hf_hub_download, snapshot_download
    from irodori_tts.checkpoint import download_hf_checkpoint

    import irodori_openai_tts.runtime  # noqa: F401  サーバーの import が通ること
    # サーバー本体と同じ呼び方(版を指定しない)
    found = {
        "モデル": download_hf_checkpoint(CHECKPOINT),
        "コーデック": hf_hub_download(repo_id="Aratako/Semantic-DACVAE-Japanese-32dim", filename="weights.pth"),
        "silentcipher": snapshot_download(repo_id="sony/silentcipher"),
    }
    for (repo, rev, _), (name, path) in zip(MODELS, found.items()):
        if rev not in Path(path).parts:
            raise SystemExit(f"{name} が固定した版ではありません: {path}")
        print(f"オフラインで見つかりました: {name}")
    tok = Path(found["モデル"]).parent.parent / "tokenizer"
    if not (tok.exists() or (Path(found["モデル"]).parent / "tokenizer").exists()):
        raise SystemExit("tokenizer が見つかりません")


if __name__ == "__main__":
    verify() if "--verify" in sys.argv else fetch()
