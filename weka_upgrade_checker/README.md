# weka_upgrade_checker (moved)

The upgrade checker now lives in [weka/weka_upgrade_checker](https://github.com/weka/weka_upgrade_checker)
and ships in the [wekatools](https://github.com/weka/wekatools/releases/latest) binary:

```bash
curl -LO https://github.com/weka/wekatools/releases/latest/download/wekatools-linux-x86_64
chmod +x wekatools-linux-x86_64
./wekatools-linux-x86_64 upgrade-checker --help
```

`weka_upgrade_checker.py` here only prints this notice. Copies of the old checker check it for
their latest version, so they report that they are out of date.
