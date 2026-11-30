import { triangulate } from '../src/core/gl/waterMask';

/** Total area of mercator triangles (x, y pairs). */
function area(tris: Float32Array): number {
  let a = 0;
  for (let i = 0; i < tris.length; i += 6) {
    const [x0, y0, x1, y1, x2, y2] = Array.from(tris.slice(i, i + 6)) as number[];
    a += Math.abs((x1! - x0!) * (y2! - y0!) - (x2! - x0!) * (y1! - y0!)) / 2;
  }
  return a;
}

const mx = (lon: number) => (lon + 180) / 360;

test('sea polygons become mercator triangles; islands (holes) stay out', () => {
  const outer = [
    [0, 0],
    [10, 0],
    [10, 10],
    [0, 10],
    [0, 0],
  ];
  const island = [
    [4, 4],
    [6, 4],
    [6, 6],
    [4, 6],
    [4, 4],
  ];
  const sea = triangulate([{ type: 'Polygon', coordinates: [outer] }]);
  const withIsland = triangulate([{ type: 'Polygon', coordinates: [outer, island] }]);
  expect(sea.length % 6).toBe(0);
  // x spans 10 degrees of longitude in mercator units (float32)
  const xs = Array.from(sea).filter((_, i) => i % 2 === 0);
  expect(Math.min(...xs)).toBeCloseTo(mx(0), 6);
  expect(Math.max(...xs)).toBeCloseTo(mx(10), 6);
  // the island removes its share of the area (mercator stretch is small at these latitudes)
  const ratio = area(withIsland) / area(sea);
  expect(ratio).toBeGreaterThan(0.95);
  expect(ratio).toBeLessThan(0.97);
});

test('multipolygons are all kept and other geometry types ignored', () => {
  const square = (x: number) => [
    [
      [x, 60],
      [x + 1, 60],
      [x + 1, 61],
      [x, 61],
      [x, 60],
    ],
  ];
  const one = triangulate([{ type: 'Polygon', coordinates: square(5) }]);
  const two = triangulate([
    { type: 'MultiPolygon', coordinates: [square(5), square(8)] },
    {
      type: 'LineString',
      coordinates: [
        [0, 0],
        [1, 1],
      ],
    },
  ]);
  expect(two.length).toBe(2 * one.length);
});
