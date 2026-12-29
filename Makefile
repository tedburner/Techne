PYTHON ?= python3

.PHONY: test validate verify-generated regenerate package verify-package check-scripts

test: check-scripts validate verify-generated verify-package
	$(PYTHON) -B -m unittest discover -s tests

check-scripts:
	git diff --check
	@for file in install.sh uninstall.sh; do sh -n "$$file" || exit 1; done
	@for file in scripts/*.sh; do bash -n "$$file" || exit 1; done

validate:
	$(PYTHON) -B scripts/validate_skills.py

regenerate:
	$(PYTHON) -B scripts/build_metadata.py

verify-generated:
	$(PYTHON) -B scripts/build_metadata.py --check

package:
	$(PYTHON) -B scripts/package_skills.py

verify-package:
	$(PYTHON) -B scripts/package_skills.py --check
