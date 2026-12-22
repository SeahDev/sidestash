# Commands

- Run locally: `./run-local.sh`
- Sidestash tests: `uv run --no-project --python 3.12 --with-requirements requirements.txt python -m unittest discover -s tests -p 'test_*.py' -v`
- Pretend App Store container, for tests and screenshots (prints the `APPSTORE_URL` and `APPSTORE_TOKEN` to start Sidestash with; `--help` lists the states): `uv run --no-project --python 3.12 --with-requirements requirements.txt python tests/fake_companion.py`
- App Store container tests: `uv run --no-project --python 3.12 --with-requirements appstore/requirements.txt --with httpx==0.28.1 python -m unittest tests.appstore.test_appstore`
- Build images: `docker build -t sidestash .` and `docker build --platform linux/amd64 -f appstore/Dockerfile -t sidestash-appstore .`
