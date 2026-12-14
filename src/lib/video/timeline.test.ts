import { describe, expect, it } from 'vitest';
import { inPart, kindLabel, localTime, nextAfter, ordered, segmentAt } from './timeline.js';

const seg = (id: string, part: number, offset: number, duration: number) => ({ id, part, offset, duration });

// Part 0: 0..60 (one source); part 1 starts at 100: 100..130, a source switch, 130..160.
const segs = [seg('c', 1, 130, 30), seg('a', 0, 0, 60), seg('b', 1, 100, 30)];

describe('segmentAt', () => {
  it('finds the segment playing at a time', () => {
    expect(segmentAt(segs, 0)?.id).toBe('a');
    expect(segmentAt(segs, 59.9)?.id).toBe('a');
    expect(segmentAt(segs, 100)?.id).toBe('b');
    expect(segmentAt(segs, 145)?.id).toBe('c');
  });

  it('the end of a segment is not in it', () => {
    expect(segmentAt(segs, 60)).toBeNull();
    expect(segmentAt(segs, 130)?.id).toBe('c');
    expect(segmentAt(segs, 160)).toBeNull();
  });

  it('is null where no video was recorded', () => {
    expect(segmentAt(segs, 80)).toBeNull();
    expect(segmentAt([], 5)).toBeNull();
    expect(segmentAt(segs, -1)).toBeNull();
  });

  it('takes the later one where two overlap', () => {
    expect(segmentAt([seg('x', 0, 0, 50), seg('y', 0, 40, 20)], 45)?.id).toBe('y');
  });
});

describe('localTime', () => {
  it('counts from the segment start and stays inside the file', () => {
    expect(localTime(segs[2], 112.5)).toBe(12.5);
    expect(localTime(segs[2], 90)).toBe(0);
    expect(localTime(segs[2], 200)).toBe(30);
  });
});

describe('ordering helpers', () => {
  it('orders by offset', () => {
    expect(ordered(segs).map((s) => s.id)).toEqual(['a', 'b', 'c']);
  });

  it('finds the next segment after a gap', () => {
    expect(nextAfter(segs, 70)?.id).toBe('b');
    expect(nextAfter(segs, 150)).toBeNull();
  });

  it('lists a part’s segments', () => {
    expect(inPart(segs, 1).map((s) => s.id)).toEqual(['b', 'c']);
    expect(inPart(segs, 2)).toEqual([]);
  });

  it('names kinds', () => {
    expect(kindLabel('monitor')).toBe('Screen');
    expect(kindLabel('all_monitors')).toBe('All monitors');
    expect(kindLabel('file')).toBe('Video file');
    expect(kindLabel('other')).toBe('other');
  });
});
