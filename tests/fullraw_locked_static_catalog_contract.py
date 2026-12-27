"""真实可执行程序测试：原画布静态槽位、原版清单和已确认轮廓锁。"""
from pathlib import Path
import copy
import hashlib
import json
import os
import subprocess
import tempfile
import unittest

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
EXE = Path(os.environ.get('H3TIEREXPORT_EXE', ROOT / 'build/candidate/H3TierExport.exe'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')


def ref(path):
    return {'path': str(path), 'sha256': sha(path)}


def image_ref(path):
    with Image.open(path) as im:
        return {**ref(path), 'pixels': list(im.size), 'rgba_sha256': hashlib.sha256(im.convert('RGBA').tobytes()).hexdigest()}


class LockedStaticCatalog(unittest.TestCase):
    def setUp(self):
        parent = ROOT / 'build/tests'
        parent.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix='locked-static-', dir=parent)
        self.root = Path(self.tmp.name).resolve()
        self.source_dir = self.root / 'source' / 'TESTROAD'
        self.ref_dir = self.root / 'official' / 'TESTROAD'
        self.lock_dir = self.root / 'locked' / 'TESTROAD'
        for p in (self.source_dir, self.ref_dir, self.lock_dir):
            p.mkdir(parents=True)
        self.lineage = self.root / 'lineage.json'
        write(self.lineage, {'role': 'synthetic test provenance'})
        self.geometry = {'canvas_1x': [8, 8], 'crop_1x': [4, 4], 'origin_1x': [2, 2]}
        self.items = []
        entries, projection = [], []
        for slot in range(2):
            name = f'0_{slot}.png'
            image = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
            for y in range(16, 48):
                for x in range(16, 48):
                    image.putpixel((x, y), (80 + slot, 130, 170, 255))
            image.save(self.source_dir / name)
            image.save(self.lock_dir / name)
            Image.new('RGBA', (8, 8), (0, 0, 0, 0)).save(self.ref_dir / name)
            key = ['def', 'TESTROAD', 0, slot]
            eq = hashlib.sha256(json.dumps(key).encode()).hexdigest()
            entries.append({'key': key, 'targets': self.geometry, 'equivalence_class': eq})
            projection.append({'key': key, 'targets': self.geometry, 'source_equivalence_class': eq})
            self.items.append({'id': f'TESTROAD_0_{slot}', 'key': key,
                'source': image_ref(self.source_dir / name), 'source_layout': 'full-native-canvas',
                'contour_reference': image_ref(self.lock_dir / name), 'lineage': [ref(self.lineage)]})
        self.projection = self.root / 'projection.json'
        self.contract = self.root / 'native.json'
        write(self.projection, {'frames': projection})
        write(self.contract, {'projection_source': ref(self.projection), 'entries': entries})
        self.spec = {'schema': 'h3.master-expand.fullraw-spec.v3', 'target_scale': 3,
            'native_contracts': [ref(self.contract)], 'items': self.items,
            'frame_set_classification': 'fullraw-locked-static-catalog-v1',
            'official_reference_root': str(self.root / 'official')}
        self.spec_path = self.root / 'spec.json'
        self.batch = self.root / 'batch.json'
        self.output = self.root / 'output'
        self.save_spec()

    def tearDown(self):
        self.tmp.cleanup()

    def save_spec(self):
        write(self.spec_path, self.spec)

    def call(self, args, ok=True):
        result = subprocess.run([str(EXE), *map(str, args)], capture_output=True,
                                encoding='utf-8', errors='replace', timeout=180)
        self.assertEqual(result.returncode == 0, ok, (result.stdout + result.stderr)[-5000:])
        return result.stdout + result.stderr

    def plan(self, ok=True):
        return self.call(['expand-plan', '--fullraw-spec', self.spec_path,
                          '--fullraw-spec-sha256', sha(self.spec_path),
                          '--output-root', self.output, '--out', self.batch], ok)

    def test_full_batch_runs_and_verifies(self):
        self.plan()
        self.call(['expand', '--batch', self.batch, '--workers', 1, '--memory-gib', 1])
        result = self.call(['expand-verify', '--batch', self.batch, '--workers', 1, '--memory-gib', 1])
        self.assertEqual(len(list(self.output.glob('*-crop-3x.png'))), 2)
        self.assertIn('VERIFIED', result)

    def test_missing_official_slot_is_rejected(self):
        self.spec['items'].pop()
        self.save_spec()
        self.assertIn('OFFICIAL_FRAME_SET_MISMATCH', self.plan(ok=False))
        self.assertFalse(self.output.exists())

    def test_wrong_native_key_is_rejected(self):
        # Slot 0 must not silently import slot 1 pixels even with valid image hashes.
        self.spec['items'][0]['source'] = image_ref(self.source_dir / '0_1.png')
        self.save_spec()
        self.assertIn('DUPLICATE_SOURCE_FRAME', self.plan(ok=False))

    def test_swapped_images_cannot_keep_other_slot_keys(self):
        first = copy.deepcopy(self.spec['items'][0]['source'])
        self.spec['items'][0]['source'] = self.spec['items'][1]['source']
        self.spec['items'][1]['source'] = first
        self.save_spec()
        self.assertIn('FULLRAW_LOCKED_CATALOG_SOURCE_KEY_MISMATCH', self.plan(ok=False))

    def test_changed_locked_contour_is_rejected(self):
        path = self.source_dir / '0_0.png'
        with Image.open(path) as im:
            edited = im.copy()
        for y in range(16, 32):
            for x in range(16, 48):
                edited.putpixel((x, y), (0, 0, 0, 0))
        edited.save(path)
        self.spec['items'][0]['source'] = image_ref(path)
        self.save_spec()
        self.assertIn('FULLRAW_CONTOUR_REFERENCE_SUPPORT_DRIFT', self.plan(ok=False))

    def test_reference_or_batch_classification_drift_is_rejected(self):
        self.plan()
        official = self.ref_dir / '0_0.png'
        Image.new('RGBA', (8, 8), (10, 10, 10, 255)).save(official)
        self.assertIn('FULLRAW_LOCKED_CATALOG_INVENTORY_DRIFT', self.call(['expand-check', '--batch', self.batch], ok=False))

    def test_classification_cannot_be_removed_after_plan(self):
        self.plan()
        data = json.loads(self.batch.read_text(encoding='utf-8'))
        data.pop('frame_set_classification')
        write(self.batch, data)
        self.assertIn('FULLRAW_LOCKED_CATALOG_CLASSIFICATION_DRIFT', self.call(['expand-check', '--batch', self.batch], ok=False))

    def test_frozen_contour_reference_drift_blocks_execution(self):
        self.plan()
        path = self.lock_dir / '0_0.png'
        with Image.open(path) as im:
            changed = im.copy()
        changed.putpixel((18, 18), (0, 0, 0, 0))
        changed.save(path)
        self.assertIn('FULLRAW_REFERENCE_DRIFT', self.call(['expand-check', '--batch', self.batch], ok=False))

    def narrow_native_road(self):
        # 本来就窄的道路占整格宽度的 1/4；透明边对应原生 crop，不能被当作缩小构图。
        geometry = {'canvas_1x': [8, 8], 'crop_1x': [2, 8], 'origin_1x': [3, 0]}
        for slot in range(2):
            im = Image.new('RGBA', (64, 64))
            for y in range(64):
                for x in range(24, 40):
                    im.putpixel((x, y), (80, 130, 170, 255))
            name = f'0_{slot}.png'
            im.save(self.source_dir / name)
            im.save(self.lock_dir / name)
            self.spec['items'][slot]['source'] = image_ref(self.source_dir / name)
            self.spec['items'][slot]['contour_reference'] = image_ref(self.lock_dir / name)
        projection = json.loads(self.projection.read_text(encoding='utf-8'))
        for row in projection['frames']:
            row['targets'] = geometry
        write(self.projection, projection)
        contract = json.loads(self.contract.read_text(encoding='utf-8'))
        contract['projection_source'] = ref(self.projection)
        for row in contract['entries']:
            row['targets'] = geometry
        write(self.contract, contract)
        self.spec['native_contracts'] = [ref(self.contract)]
        self.save_spec()

    def test_locked_native_narrow_road_keeps_its_crop(self):
        self.narrow_native_road()
        self.plan()
        self.call(['expand', '--batch', self.batch, '--workers', 1, '--memory-gib', 1])
        self.call(['expand-verify', '--batch', self.batch, '--workers', 1, '--memory-gib', 1])
        for file in self.output.glob('*-crop-3x.png'):
            with Image.open(file) as im:
                self.assertEqual(im.size, (6, 24))
        for file in (self.output / 'receipts').glob('*.json'):
            receipt = json.loads(file.read_text(encoding='utf-8'))
            self.assertTrue(receipt['native_locked_contour_padding_exception'])
            proof = receipt['full_raw_sampling_domain']['source_proof']['contour_lock']
            self.assertEqual(proof['intersection_pixels'], proof['union_pixels'])
            self.assertFalse(proof['reference_color_used'])

    def test_unlocked_v2_keeps_existing_padding_gate(self):
        self.narrow_native_road()
        self.spec['schema'] = 'h3.master-expand.fullraw-spec.v2'
        self.spec.pop('frame_set_classification')
        self.spec.pop('official_reference_root')
        self.spec['items'] = [self.spec['items'][0]]
        self.spec['items'][0].pop('contour_reference')
        self.save_spec()
        self.plan()
        self.assertIn('master canvas is padded', self.call(['expand', '--batch', self.batch, '--workers', 1, '--memory-gib', 1], ok=False))


if __name__ == '__main__':
    unittest.main()
