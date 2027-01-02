"""Keep the GitHub landing-page version aligned with packaged source."""
import json
from pathlib import Path
import re


def test_current_readme_badges_and_downloads_match_version():
    root = Path(__file__).resolve().parents[1]
    version = (root / 'VERSION').read_text().strip()
    assert json.loads((root / 'package.json').read_text())['version'] == version
    prerelease = '-' in version
    stable_versions = set()
    for readme in [root / 'README.md', *sorted((root / 'README').glob('*.md'))]:
        content = readme.read_text()
        badges = re.findall(r'img\.shields\.io/badge/version-([\d.]+)-', content)
        summaries = re.findall(r'<summary><b>v([\d.]+)</b>', content)
        downloads = re.findall(r'releases/download/v([\d.]+)/ccb-mobile-v([\d.]+)\.apk', content)
        if prerelease:
            # A prerelease never rewrites the stable homepage: every README keeps
            # one shared numeric stable version with its published mobile APK,
            # and the prerelease identity is not advertised on the homepage.
            assert badges and len(set(badges)) == 1, str(readme)
            assert summaries and summaries[0] == badges[0], str(readme)
            assert downloads and all(pair == (badges[0], badges[0]) for pair in downloads), str(readme)
            assert f'ccb-{version}' not in content, str(readme)
        else:
            assert badges == [version], str(readme)
            assert summaries and summaries[0] == version, str(readme)
            assert downloads and all(pair == (version, version) for pair in downloads), str(readme)
        stable_versions.update(badges)
    assert stable_versions
    stable = stable_versions.pop()
    notes = (root / 'docs' / 'releases' / f'v{stable}.md').read_text()
    assert '## English' in notes and '## 中文' in notes
    if prerelease:
        notes_path = root / 'docs' / 'releases' / f'ccb-{version}.md'
        assert notes_path.is_file()
        notes = notes_path.read_text()
        assert '## English' in notes and '## 中文' in notes
