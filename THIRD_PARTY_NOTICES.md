# 第三方套件

這個專案的原始碼沒有內含第三方程式碼；前端也沒有使用外部函式庫。
以下套件在建立 Docker 映像時由 pip 從 PyPI 安裝，各自依原授權條款使用，授權原文在各套件的安裝目錄內。
直接相依的版本釘在 `app/requirements.txt`，其餘版本以安裝當下為準。

## 直接相依

| 套件 | 版本 | 授權 | 來源 |
|---|---|---|---|
| bcrypt | 5.0.0 | Apache-2.0 | https://github.com/pyca/bcrypt |
| cryptography | 50.0.0 | Apache-2.0 OR BSD-3-Clause | https://github.com/pyca/cryptography |
| fastapi | 0.141.1 | MIT | https://github.com/fastapi/fastapi |
| httpx | 0.28.1 | BSD-3-Clause | https://github.com/encode/httpx |
| itsdangerous | 2.2.0 | BSD-3-Clause | https://github.com/pallets/itsdangerous |
| pydantic | 2.13.4 | MIT | https://github.com/pydantic/pydantic |
| python-dotenv | 1.2.3 | BSD-3-Clause | https://github.com/theskumar/python-dotenv |
| python-multipart | 0.0.32 | Apache-2.0 | https://github.com/Kludex/python-multipart |
| starlette | 1.3.1 | BSD-3-Clause | https://github.com/Kludex/starlette |
| uvicorn | 0.52.1 | BSD-3-Clause | https://github.com/Kludex/uvicorn |

## 間接相依

| 套件 | 授權 | 來源 |
|---|---|---|
| annotated-doc | MIT | https://github.com/fastapi/annotated-doc |
| annotated-types | MIT | https://github.com/annotated-types/annotated-types |
| anyio | MIT | https://github.com/agronholm/anyio |
| certifi | MPL-2.0 | https://github.com/certifi/python-certifi |
| cffi | MIT-0 | https://github.com/python-cffi/cffi |
| click | BSD-3-Clause | https://github.com/pallets/click |
| h11 | MIT | https://github.com/python-hyper/h11 |
| httpcore | BSD-3-Clause | https://github.com/encode/httpcore |
| idna | BSD-3-Clause | https://github.com/kjd/idna |
| pycparser | BSD-3-Clause | https://github.com/eliben/pycparser |
| pydantic-core | MIT | https://github.com/pydantic/pydantic-core |
| typing-inspection | MIT | https://github.com/pydantic/typing-inspection |
| typing-extensions | PSF-2.0 | https://github.com/python/typing_extensions |

測試另外使用 pytest（MIT）。映像的基底是 Docker 官方的 `python:3.12-slim`，內含 Python 與 Debian 的套件，依各自的授權條款。
