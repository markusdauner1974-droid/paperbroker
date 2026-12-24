from setuptools import setup

setup(name='paperbroker',
      version='0.1.3',
      description='PaperBroker',
      author='Philip ODonnell',
      author_email='philip@postral.com',
      url='https://github.com/philipodonnell/paperbroker',
      packages=['paperbroker',
               'paperbroker.adapters',
               'paperbroker.adapters.earnings',
               'paperbroker.adapters.quotes',
               'paperbroker.logic',
               'paperbroker.texts',
               ],
        install_requires=[
            'arrow',
            'requests',
            # api.nasdaq.com accepts only a browser-shaped client since
            # 2026-12-24; curl_cffi carries the TLS/HTTP2 fingerprint.
            'curl_cffi>=0.7,<1',
            # B-13: the server imports flask; requirements.txt already had it
            'flask>=3.1',
            # Die Aktienanalyse laeuft im selben Prozess (routes/quality.py):
            # ihre beiden Abhaengigkeiten gehoeren damit hierher.
            'yfinance>=1.4.1,<2',
            'beautifulsoup4>=4.11,<5',
            # Die Kennzahlen der Originalberichte kommen als XLSX.
            'openpyxl>=3.1,<4',
        ],
        # B-13: templates/ holds screen.html but is not a python package
        # (no __init__.py), so it needs an explicit data declaration.
        # static/ carries the self-hosted webfonts and their @font-face rules -
        # without them an installed wheel renders in the fallback stack.
        package_data={
            'paperbroker': ['templates/*.html', 'static/*.css', 'static/*.js',
                            'static/fonts/*.woff2']
        }
     )
