"""The echarts the widgets recipe draws with (docs/spec/recipes.md#client-side-widgets).

`dist/echarts.min.js` from `https://registry.npmjs.org/echarts/-/echarts-6.1.0.tgz`, byte
for byte, in the test project's static files, with its sha256.
"""

VERSION = "6.1.0"
STATIC_PATH = f"testapp/echarts-{VERSION}.min.js"
SHA256 = "b66b25aeb4df84e33199dc21694014d336d222cbd9deb0e5a7c14bd6aa0d0fd0"
