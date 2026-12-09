# how to test in a sandbox on faraday, without touching /root/r2lab-nightly

DEV_DIR = /tmp/r2lab-nightly-dev
# the sandbox venv lives outside $(DEV_DIR) so that rsync never touches it
VENV = /root/venvs/r2lab-nightly-dev

# pyproject.toml and uv.lock go along, as uv needs them to build the venv
r2lab:
	rsync -ai nightly.py nightmail.py decisions.py pyproject.toml uv.lock faraday:$(DEV_DIR)/
	@echo "===== once copied, do the following as root on faraday"
	@echo "one-time, create the sandbox on the system python:"
	@echo "  uv venv $(VENV) --python /usr/bin/python3"
	@echo "then install the versions pinned in uv.lock - first time,"
	@echo "and whenever pyproject.toml or uv.lock changed:"
	@echo "  UV_PROJECT_ENVIRONMENT=$(VENV) uv sync --frozen --no-dev --project $(DEV_DIR)"
	@echo "====="
	@echo "and run with (the venv must be activated as nightly.py forks 'rhubarbe bye'):"
	@echo "  source $(VENV)/bin/activate"
	@echo "  cd $(DEV_DIR)"
	@echo "  python nightly.py     # add --dry-run to skip the image loading"

.PHONY: r2lab
