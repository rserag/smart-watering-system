'use client';

import type { SoilProbe } from './garden-shared';

const depthName = (layer: number, count: number) => layer === 1 ? 'top' : layer === count ? 'bottom' : 'middle';

export function probeStatus(status: string) {
  return ({ ok: 'Reading', not_polled: 'Not polled yet', timeout: 'No reply', bad_crc: 'Garbled reply', wrong_address: 'Wrong address replied', exception: 'Probe refused request', malformed: 'Unexpected reply', out_of_range: 'Value out of range' } as Record<string, string>)[status] ?? status;
}

export default function SoilProfile({ probe }: { probe: SoilProbe }) {
  return <section className="garden-soil-profile" aria-labelledby="soil-profile-heading">
    <div className="garden-section-heading"><h3 id="soil-profile-heading">Soil profile</h3><span className="garden-caption">SEM2255 probe · volumetric water content</span></div>
    {!probe.started && <p className="garden-field-error" role="alert">The controller could not start the RS-485 port.</p>}
    <ul>{probe.layers.map(layer => {
      const value = layer.moisturePercent;
      return <li key={layer.layer}>
        <span><strong>Layer {layer.layer}</strong> <small>{depthName(layer.layer, probe.layers.length)}{layer.layer === probe.drivingLayer ? ' · drives this zone' : ''}</small></span>
        <span className="garden-moisture-track" aria-hidden="true"><span style={{ width: value != null && layer.fresh ? `${Math.min(100, value)}%` : '0%' }} /></span>
        <span>{value != null && layer.fresh ? <strong>{value.toFixed(1)}%</strong> : '—'} <small>{layer.status === 'ok' && !layer.fresh ? 'Stale reading' : probeStatus(layer.status)}</small></span>
      </li>;
    })}</ul>
    <p className="garden-caption">Readings refresh every 60 seconds. This zone only records until watering is enabled for it.</p>
  </section>;
}
