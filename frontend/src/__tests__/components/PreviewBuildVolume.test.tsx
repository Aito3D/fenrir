/**
 * The previews draw the bed the file was prepared for (#3813).
 *
 * A library file, a printer file and the G-code viewer page all fell back to
 * a 256 x 256 mm bed, so a 300 mm part sliced for an H2D hung off the grid.
 * Each now passes the build volume its plates (or the archive capabilities)
 * report, and keeps the default when the file does not say.
 *
 * Fenrir: library files, archives and the G-code page open in PartViewerModal,
 * which reads the plates' build_volume itself; only the printer-file modal
 * still uses the viewers mocked here.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { FileManagerModal } from '../../components/FileManagerModal';

type Volume = { x: number; y: number; z: number } | undefined;
const volumeText = (v: Volume) => (v ? `${v.x}x${v.y}x${v.z}` : 'default');

vi.mock('../../components/ModelViewer', () => ({
  ModelViewer: ({ buildVolume }: { buildVolume?: Volume }) => (
    <div data-testid="model-viewer" data-volume={volumeText(buildVolume)} />
  ),
}));
vi.mock('../../components/GcodeToolpathViewer', () => ({
  GcodeToolpathViewer: ({ buildVolume }: { buildVolume?: Volume }) => (
    <div data-testid="toolpath-viewer" data-volume={volumeText(buildVolume)} />
  ),
}));

const H2D = { x: 350, y: 320, z: 325 };

const plates = (build_volume: Volume | null) => ({
  file_id: 7,
  filename: 'h2d.gcode.3mf',
  is_multi_plate: false,
  plates: [],
  build_volume,
});

describe('preview bed size (#3813)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('draws a printer file on its bed in both tabs', async () => {
    server.use(
      http.get('/api/v1/printers/:id/files', () =>
        HttpResponse.json({
          files: [{ name: 'h2d.gcode.3mf', path: '/cache/h2d.gcode.3mf', size: 10, is_directory: false, mtime: null }],
        }),
      ),
      http.get('/api/v1/printers/:id/storage', () => HttpResponse.json({ used_bytes: 1, free_bytes: 1 })),
      http.get('/api/v1/printers/:id/files/plates', () =>
        HttpResponse.json({ printer_id: 1, path: '/cache/h2d.gcode.3mf', ...plates(H2D) }),
      ),
    );
    render(<FileManagerModal printerId={1} printerName="H2D" onClose={vi.fn()} />);
    await screen.findByText('h2d.gcode.3mf');
    fireEvent.click(screen.getByTitle('3D View'));
    // The bed comes with the plates, which can answer after the viewer mounts (#3893).
    await waitFor(() =>
      expect(screen.getByTestId('model-viewer').getAttribute('data-volume')).toBe('350x320x325'),
    );
    fireEvent.click(screen.getByRole('button', { name: /G-code/i }));
    await waitFor(() =>
      expect(screen.getByTestId('toolpath-viewer').getAttribute('data-volume')).toBe('350x320x325'),
    );
  });
});
