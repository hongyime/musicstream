import { describe, expect, it } from 'vitest';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name: string) => {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) return name === '__tests__' ? [] : sources(p);
    return /\.tsx?$/.test(name) && !/\.test\./.test(name) ? [p] : [];
  });
}

describe('no blocking browser dialogs', () => {
  it('never calls alert() or confirm() in app code', () => {
    const offenders = sources(join(__dirname, '..')).filter((f) =>
      /\b(alert|confirm)\(/.test(readFileSync(f, 'utf8')));
    expect(offenders).toEqual([]);
  });
});
