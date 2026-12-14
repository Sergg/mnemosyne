import { expect, test, type Page } from '@playwright/test';
import { importMeeting, openApp } from './fixtures';

const BACKEND = 'http://127.0.0.1:8018';

// Screen video beside the audio, and key frames (docs/plans/2026-12-14-video-recording.md).
// Capturing audio needs PipeWire (and would record this machine), so the recording's answers
// are stood in for, as in resume.spec.ts; the recorder itself is tested in pytest (test_video.py).
// The meeting view gets a meeting with a video segment and a key frame read with the demo OCR
// text (backend demo.DEMO_OCR / DEMO_DESCRIPTION).
const DEMO_OCR = 'Q4 roadmap\nMigration in October\nMobile regression: owner TBD';
const DEMO_DESCRIPTION =
  'A slide titled Q4 roadmap: the migration ships in October; the mobile regression has no owner yet.';
const NAMES = ['video-recording', 'video-meeting'];

test.afterEach(async ({ request }) => {
  const sessions: { id: string; name: string }[] = await (await request.get(`${BACKEND}/api/sessions`)).json();
  for (const s of sessions.filter((x) => NAMES.includes(x.name))) await request.delete(`${BACKEND}/api/sessions/${s.id}`);
});

const MIC = {
  id: 1,
  name: 'e2e-mic',
  description: 'Test microphone',
  media_class: 'Audio/Source',
  is_input: true,
  is_output: false,
  is_monitor: false,
  is_echo_cancelled: false
};

/** This computer can record every kind; the system's dialog chooses (Linux portal); nothing remembered. */
async function canRecordVideo(page: Page) {
  await page.route(/\/api\/video\/doctor$/, (route) =>
    route.fulfill({
      json: {
        platform: 'linux',
        kinds: ['window', 'monitor', 'all_monitors'],
        encoders: ['software'],
        portal: true,
        restore: true,
        playback_h264: true,
        missing: [],
        error: '',
        team_server: false
      }
    })
  );
  await page.route(/\/api\/video\/sources$/, (route) => route.fulfill({ json: { portal: true, displays: [] } }));
  await page.route(/\/api\/video\/remembered$/, (route) => route.fulfill({ json: [] }));
}

function keyframe(at: number, extra: Record<string, unknown> = {}) {
  return {
    id: `k${at}`,
    at,
    segment_id: 's1',
    note: '',
    origin: 'manual',
    image: `${'a'.repeat(64)}.webp@320x180`,
    ocr_text: null,
    description: null,
    recognized_with: null,
    created_at: new Date().toISOString(),
    created_by: '',
    ...extra
  };
}

// A 1x1 PNG for the key frame pictures.
const PIXEL = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
  'base64'
);

test('record with video: the indicator, a key frame, stop', async ({ page, request }) => {
  const { id } = await (await request.post(`${BACKEND}/api/sessions`, { data: { name: 'video-recording' } })).json();
  await canRecordVideo(page);
  await page.route(/\/api\/devices$/, (route) => route.fulfill({ json: [MIC] }));
  let startBody: Record<string, unknown> | null = null;
  await page.route(/\/api\/audio\/start$/, async (route) => {
    startBody = route.request().postDataJSON();
    await route.fulfill({
      json: {
        session_id: id,
        recording_id: 'e2e-recording',
        message: 'Recording started',
        live_job_id: null,
        clock: null,
        video: { state: 'recording', kind: 'monitor', label: 'Test screen', reason: '', code: '', warning: '' }
      }
    });
  });
  let framed = false;
  await page.route(new RegExp(`/api/sessions/${id}/keyframes$`), (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    framed = true;
    return route.fulfill({ json: keyframe(4) });
  });
  await page.route(new RegExp(`/api/audio/stop/${id}$`), async (route) => {
    const session = await (await request.get(`${BACKEND}/api/sessions/${id}`)).json();
    await route.fulfill({ json: { session, job_id: null, message: 'Stopped', will_transcribe: false } });
  });

  await openApp(page);
  await page.getByText('video-recording').first().click();
  await page.getByText('Test microphone').click();
  const choice = page.getByRole('radiogroup', { name: 'Record the screen' });
  await choice.getByRole('radio', { name: 'Screen' }).click();
  await expect(page.getByText('When you start, the system asks what to share.')).toBeVisible();

  await page.getByRole('button', { name: 'Record', exact: true }).click();
  const indicator = page.getByTestId('video-indicator');
  await expect(indicator).toContainText('Test screen');
  expect(startBody).toMatchObject({ device_ids: [1], video: { kind: 'monitor', auto: false, remember: true } });

  await page.getByTitle('Keep the frame on screen now as a key frame').first().click();
  await expect(page.getByText('Frame kept at 0:04')).toBeVisible();
  expect(framed).toBe(true);

  // The menu changes the source or stops the video; the audio goes on.
  await indicator.click();
  await expect(page.getByRole('menuitem', { name: /Change video source/ })).toBeVisible();
  await expect(page.getByRole('menuitem', { name: 'Stop video' })).toBeVisible();
  await page.keyboard.press('Escape');

  await page.getByTitle(/^Stop recording/).click();
  await expect(indicator).toBeHidden();
});

test('a meeting with video shows the player and its key frames', async ({ page }, info) => {
  // The meeting as the backend gives it, with the video and key frame a recording would have left.
  await page.route(/\/api\/sessions\/[0-9a-f]+$/, async (route) => {
    if (route.request().method() !== 'GET') return route.fallback();
    const response = await route.fetch();
    const session = await response.json();
    if (session.name === 'video-meeting') {
      session.video_segments = [
        {
          id: 's1',
          part: 0,
          start: 0,
          offset: 0,
          duration: 20,
          kind: 'monitor',
          label: 'Test screen',
          width: 320,
          height: 180,
          fps: 10,
          codec: 'h264',
          path: '',
          size: 1000,
          created_at: new Date().toISOString()
        }
      ];
      session.keyframes = [
        keyframe(7, { note: 'Roadmap slide', ocr_text: DEMO_OCR, description: DEMO_DESCRIPTION, recognized_with: 'demo' })
      ];
    }
    await route.fulfill({ response, json: session });
  });
  await page.route(/\/keyframes\/[^/]+\/image/, (route) => route.fulfill({ body: PIXEL, contentType: 'image/png' }));
  let markedAt: number | null = null;
  await page.route(/\/api\/sessions\/[0-9a-f]+\/keyframes$/, (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    markedAt = route.request().postDataJSON().at;
    return route.fulfill({ json: keyframe(markedAt ?? 0) });
  });

  await openApp(page);
  await importMeeting(page, info.outputDir, 'video-meeting');

  const video = page.getByRole('region', { name: 'Video' });
  await expect(video).toBeVisible();
  await expect(video).toContainText('Test screen');
  await expect(video.getByRole('button', { name: 'Show the video' })).toBeVisible();

  const frames = page.getByRole('region', { name: 'Key frames' });
  await expect(frames).toContainText('Roadmap slide');
  await expect(frames).toContainText(DEMO_DESCRIPTION);
  await expect(frames).toContainText('Read with demo');
  await frames.getByText('Text on screen').click();
  await expect(frames.locator('pre')).toContainText('Q4 roadmap');
  await expect(frames.getByRole('img', { name: 'Roadmap slide' })).toBeVisible();

  // A frame at a transcript line's moment.
  await page.getByRole('button', { name: 'Frame at line 3' }).click();
  await expect(page.getByText(/Frame kept at 0:0\d/)).toBeVisible();
  expect(markedAt).not.toBeNull();
});
