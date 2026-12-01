import { build } from 'esbuild';
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const result = await build({
  entryPoints: ['src/app.ts'],
  bundle: true,
  minify: true,
  format: 'iife',
  target: 'es2020',
  write: false,
});

const artMap = {};
const artDir = 'assets/web';
if (existsSync(artDir)) {
  for (const file of readdirSync(artDir)) {
    if (!file.toLowerCase().endsWith('.webp')) continue;
    const key = file.replace(/\.webp$/i, '');
    const b64 = readFileSync(join(artDir, file)).toString('base64');
    artMap[key] = `data:image/webp;base64,${b64}`;
  }
}

let logoDataUri = '';
const logoPath = '../assets/logo.svg';
if (existsSync(logoPath)) {
  const svgB64 = readFileSync(logoPath).toString('base64');
  logoDataUri = `data:image/svg+xml;base64,${svgB64}`;
}

const injectScript = `window.__COLAB_ART__=${JSON.stringify(artMap)};window.__FLOW_LOGO__=${JSON.stringify(logoDataUri)};`;
const js = (injectScript + result.outputFiles[0].text).replace(/<\/script>/g, '<\\/script>');
const css = readFileSync('src/style.css', 'utf-8');
const html = readFileSync('src/index.html', 'utf-8')
  .replace('/*__CSS__*/', () => css)
  .replace('/*__JS__*/', () => js);

mkdirSync('dist', { recursive: true });
writeFileSync('dist/dashboard.html', html);
const bytes = Buffer.byteLength(html);
console.log('dashboard.html bytes:', bytes, 'art keys:', Object.keys(artMap).join(','));
if (bytes >= 4 * 1024 * 1024) {
  throw new Error(`dashboard.html too large: ${bytes} bytes`);
}
