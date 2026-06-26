# -*- mode: python ; coding: utf-8 -*-


block_cipher = None


a = Analysis(['chunk_cli.py'],
             pathex=[],
             binaries=[],
             datas=[('python_chunker.py', '.')],
             hiddenimports=['javalang', 'six', 'dataclasses'],
             hookspath=[],
             hooksconfig={},
             runtime_hooks=[],
             excludes=['tkinter', 'tk', 'tcl', '_tkinter', 'matplotlib', 'numpy', 'pandas'],
             win_no_prefer_redirects=False,
             win_private_assemblies=False,
             cipher=block_cipher,
             noarchive=False)
pyz = PYZ(a.pure, a.zipped_data,
             cipher=block_cipher)

exe = EXE(pyz,
          a.scripts,
          a.binaries,
          a.zipfiles,
          a.datas,
          [],
          name='JavaChunkSplitter',
          debug=False,
          bootloader_ignore_signals=False,
          strip=False,
          upx=True,
          upx_exclude=[],
          runtime_tmpdir=None,
          console=True,
          disable_windowed_traceback=False,
          target_arch=None,
          codesign_identity=None,
          entitlements_file=None)
