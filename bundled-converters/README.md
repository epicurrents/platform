# Bundled converters

The image installs every directory in here into its runtime stage with `pip install`, constrained to the versions [requirements.lock](../requirements.lock) pins. A distribution package puts the converter checkouts named with `make-bootstrap-fixture.sh --with-converter NAME` here, and an update refuses a package that drops one of them.

The repository tracks only this file. A checkout placed here by hand is installed by the next image build as well, which is how a git-checkout deployment gets a converter into its image; whatever licence the converter carries then travels with every image built from the tree. A converter used only on the development stack belongs under [recordings/converters/](../recordings/converters/) instead, where the image never sees it. See [recordings/README.md → Format converters](../recordings/README.md#format-converters).
