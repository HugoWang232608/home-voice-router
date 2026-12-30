// All icons use the same stroke and coordinate system.
const paths = {
 history:'M20 10c0 3.6-3.6 6.5-8 6.5a10 10 0 0 1-3-.5L4 18l1.2-4A5.7 5.7 0 0 1 4 10c0-3.6 3.6-6.5 8-6.5S20 6.4 20 10ZM9 8.5h6m-6 3h3m9.5 2a7 7 0 0 1-2 3.5l1 3.5-4.5-1.7a10 10 0 0 1-5 0',
 phone:'M7.5 2h9a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2h-9a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2ZM10 5h4m-3 14h2',
 logout:'M10 4H5q-2 0-2 2v12q0 2 2 2h5m-1-8h12m-5-5 5 5-5 5',
 overview:'M4 3h6v7H3V4q0-1 1-1ZM15 3h5q1 0 1 1v6h-7V4q0-1 1-1ZM3 14h7v7H4q-1 0-1-1ZM14 14h7v6q0 1-1 1h-6Z',
 devices:'M8 4h8a3 3 0 0 1 3 3v11a3 3 0 0 1-3 3H8a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3ZM12 8h.01M15 15a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z',
 tasks:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 6.8V12l3.6 2.2',
 memory:'M9.5 4A3.2 3.2 0 0 0 5 7a3.7 3.7 0 0 0-1 6.5A4 4 0 0 0 7 20a3 3 0 0 0 5-1.9V6a2.8 2.8 0 0 0-2.5-2ZM12 6a3.5 3.5 0 0 1 7 1 3.7 3.7 0 0 1 1 6.5A4 4 0 0 1 17 20a3 3 0 0 1-5-1.9M8 10a4 4 0 0 0 4-4m4 8a4 4 0 0 1-4-4M5 7l1 1m13-1-1 1m1 6-1-1M5 14l1-1',
 preview:'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2ZM7 9l3 3-3 3m6 0h4',
 logs:'M14 3H6q-1 0-1 1v16q0 1 1 1h12q1 0 1-1V8ZM14 3v5h5M9 12h6m-6 4h5',
 settings:'M10 3h4l.6 2 1.9 1.1 2.2-.5 2 3.3-1.6 1.6v2.9l1.6 1.7-2 3.3-2.2-.5-1.9 1.1-.6 2h-4l-.6-2-2-1.1-2 .5-2.1-3.3 1.6-1.7v-2.9L3.3 9l2-3.4 2.2.5L9.4 5ZM15.3 12a3.3 3.3 0 1 1-6.6 0 3.3 3.3 0 1 1 6.6 0Z',
 screen:'M4 4h16a1.5 1.5 0 0 1 1.5 1.5v11A1.5 1.5 0 0 1 20 18H4a1.5 1.5 0 0 1-1.5-1.5v-11A1.5 1.5 0 0 1 4 4ZM9 21h6m-3-3v3',
 router:'M5 4h14q2 0 2 2v2q0 2-2 2H5q-2 0-2-2V6q0-2 2-2ZM5 14h14q2 0 2 2v2q0 2-2 2H5q-2 0-2-2v-2q0-2 2-2ZM7 7h.6M7 17h.6',
 asr:'M3 10v4m4.5-8v12M12 3v18m4.5-14v10m4.5-7v4',
 mic:'M9 6a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0ZM5 10v2a7 7 0 1 0 14 0v-2m-7 9v3m-3 0h6',
 globe:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM3 12h18M12 3c-5 5-5 13 0 18 5-5 5-13 0-18Z',
 home:'M3 10l9-7 9 7v9q0 2-2 2H5q-2 0-2-2ZM10 21v-7h4v7',
 chat:'M21 11.5c0 5-4 8.5-9 8.5a10 10 0 0 1-4-.8L3 21l1.3-4.7A8 8 0 0 1 3 11.5a9 8.5 0 0 1 18 0ZM8 11h.01M12 11h.01M16 11h.01',
 layers:'M3 7l9-4 9 4-9 4ZM3 12l9 4 9-4M3 17l9 4 9-4',
 bolt:'M14 2 4.5 13H11l-1 9L20 10h-7Z',
 refresh:'M20 10a8 8 0 0 0-14-4L4 9m0-5v5h5m-5 5a8 8 0 0 0 14 4l2-3m0 5v-5h-5',
 arrow:'M4 12h16m-6-6 6 6-6 6', right:'m9 6 6 6-6 6',left:'m15 6-6 6 6 6',down:'m6 9 6 6 6-6',
 plus:'M12 5v14M5 12h14',close:'M6 6l12 12M6 18 18 6',menu:'M3 6h18M3 12h18M3 18h18',
 trash:'M3 6h18M9 6V3h6v3m-10 0 1 15h12l1-15m-9 4v7m4-7v7',
 edit:'m4 16 12-12 4 4-12 12-5 1Zm10-10 4 4',check:'m4 12 5 5L20 6',
 search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6',
 info:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 11v5m0-9v.1',
 shield:'m12 3 8 3v6q0 6-8 10-8-4-8-10V6Zm-3 9 2 2 4-5',
 calendar:'M4 5h16q1 0 1 1v14q0 1-1 1H4q-1 0-1-1V6q0-1 1-1ZM7 3v4m10-4v4M3 10h18m-14 5h2m3 0h2',
 activity:'M2 12h5l3-8 4 16 3-8h5',local:'M4 4h16v16H4ZM9 9h6v6H9Z M8 2v2m8-2v2M8 20v2m8-2v2M2 8h2m-2 8h2m16-8h2m-2 8h2',
 light:'M9 18h6m-5 3h4M9 15c0-3-3-3-3-7a6 6 0 1 1 12 0c0 4-3 4-3 7Z',
 wind:'M3 8h10a3 3 0 1 0-3-3m-7 7h16a2 2 0 1 0-2-2M3 16h10a3 3 0 1 1-3 3',
 weather:'M6 20a4 4 0 1 1 1-8 6 6 0 0 1 12 1 3.5 3.5 0 0 1-1.5 7ZM5 3v2M1 8h2M2 5l1 1M7 6l1-1',
 plug:'M6 8h12v4a6 6 0 0 1-12 0ZM9 3v5m6-5v5m-3 10v4'
}
export function icon(name,size=18) {
  return '<svg width="'+size+'" height="'+size+'" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="'+(paths[name]||paths.layers)+'"/></svg>'
}
