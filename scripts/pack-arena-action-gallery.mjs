import { execFileSync } from 'node:child_process';
import { lstatSync, readdirSync } from 'node:fs';
import { isAbsolute, join } from 'node:path';

const [, , mode, directory, archive] = process.argv;
const eightSecondModes = ['three-web', 'three-camera', 'three-curves', 'three-s4-curves', 'threert-curves', 'threert-export'];
if (!['pilot', 'full', 'scene-web', ...eightSecondModes, 'threert-s4'].includes(mode) || !isAbsolute(directory ?? '') || !isAbsolute(archive ?? '')) process.exit(61);

const roles = ['luna', 'kitsune', 'lilith', 'nako', 'queena', 'stella'];
const postureRoles = new Set(['kitsune', 'queena', 'stella']);
const basenames = [];
if (mode === 'scene-web' || eightSecondModes.includes(mode) || mode === 'threert-s4') {
  basenames.push('luna-s4-0');
} else if (mode === 'pilot') {
  basenames.push('luna-s2-0', 'luna-s2-1');
} else {
  for (const role of roles) {
    for (let pose = 1; pose <= 6; pose++) {
      for (const clip of [0, 1]) basenames.push(`${role}-s${pose}-${clip}`);
    }
    if (!postureRoles.has(role)) continue;
    for (let pose = 1; pose <= 3; pose++) {
      for (let intensity = 1; intensity <= 4; intensity++) {
        for (const clip of [0, 1, 2]) basenames.push(`${role}-p${pose}-${intensity}-${clip}`);
      }
    }
  }
}
const expected = basenames.flatMap(name => [name + '.png', name + '.mp4']).sort();
const MiB = 1024 * 1024;
const options = { timeout: 10_000, maxBuffer: 64 * 1024, stdio: ['ignore', 'pipe', 'ignore'] };
let stage = 62;
try {
  if (!lstatSync(directory).isDirectory()) process.exit(stage);
  const actual = readdirSync(directory).sort();
  if (actual.length !== expected.length || actual.some((file, index) => file !== expected[index])) process.exit(stage);

  let bytes = 0;
  for (const name of expected) {
    stage = 63;
    const filename = join(directory, name);
    const png = name.endsWith('.png');
    const stat = lstatSync(filename);
    if (!stat.isFile() || stat.nlink !== 1 || stat.size < 1 || stat.size > (png ? 2 : 4) * MiB) process.exit(stage);
    bytes += stat.size;
    if (bytes > 255 * MiB) process.exit(stage);

    stage = png ? 64 : 65;
    const metadata = JSON.parse(execFileSync('ffprobe', [
      '-v', 'error', '-protocol_whitelist', 'file', '-f', png ? 'png_pipe' : 'mov',
      '-show_entries', 'stream=codec_type,codec_name,width,height,pix_fmt:format=duration',
      '-of', 'json', filename,
    ], options));
    if (metadata.streams?.length !== 1) process.exit(stage);
    const [video] = metadata.streams;
    if (video.codec_type !== 'video') process.exit(stage);
    if (png) {
      if (video.codec_name !== 'png' || video.width !== 540 || video.height !== 960) process.exit(stage);
    } else {
      const seconds = Number(metadata.format?.duration);
      if (video.codec_name !== 'h264' || video.pix_fmt !== 'yuv420p' || video.width !== 360 || video.height !== 640
        || !(seconds > 0 && seconds <= 8.5)
        || (eightSecondModes.includes(mode) && Math.abs(seconds - 8) > 0.01)) process.exit(stage);
    }
  }
  stage = 66;
  execFileSync('zip', ['-q', '-X', '-0', archive, ...expected], { ...options, cwd: directory, timeout: 60_000 });
  if (lstatSync(archive).size > 256 * MiB) process.exit(stage);
} catch {
  process.exit(stage);
}
