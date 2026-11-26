(() => {
  const canvas = document.getElementById('levelChart');
  if (!canvas) return;
  const empty = document.getElementById('chartEmpty');
  let chart = null;
  let chartLibraryWarningShown = false;

  const byId = id => document.getElementById(id);
  const setText = (id, value, fallback = '—') => {
    const el = byId(id);
    if (el) el.textContent = value === null || value === undefined || value === '' ? fallback : value;
  };
  const numberText = value => {
    if (value === null || value === undefined || value === '') return '—';
    const n = Number(value);
    return Number.isFinite(n) ? n.toLocaleString('vi-VN', { maximumFractionDigits: 2 }) : '—';
  };
  const weatherText = value => ({
    KHONG_MUA: 'Không mưa', MUA_NHO: 'Mưa nhỏ', MUA_TO: 'Mưa to'
  }[String(value || '').toUpperCase()] || value || 'Chưa có dữ liệu');

  const sensorHealthText = value => {
    const raw = String(value || '').trim();
    if (!raw || raw.toLowerCase() === 'chưa có dữ liệu') return 'Chưa có dữ liệu';
    const matches = [...raw.matchAll(/S(\d+)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*cm/gi)];
    if (matches.length > 0) {
      return matches.map(m => `Cảm biến thứ ${m[1]}: ${m[2]} cm`).join(', ');
    }
    return raw.replace(/\bS(\d+)\s*:/gi, 'Cảm biến thứ $1: ');
  };

  const alertText = value => {
    const raw = String(value || '').trim();
    if (!raw || raw.toLowerCase() === 'không có cảnh báo') return 'Không có cảnh báo';
    const upper = raw.toUpperCase();
    const fsMatch = upper.match(/TIMEOUT_FAILSAFE_(\d+)S/);
    if (fsMatch) return `Máy bơm tạm nghỉ làm mát (chạy liên tục quá ${fsMatch[1]} giây)`;
    if (upper.includes('TIMEOUT_FAILSAFE') || upper.includes('PUMP_FAILSAFE') || upper.includes('FAILSAFE')) {
      return 'Máy bơm tạm nghỉ làm mát để bảo vệ động cơ';
    }
    if (upper.includes('ABNORMAL_FLOOD') || upper.includes('PIPE_BURST')) {
      return 'Nước dâng bất thường khi trời tạnh ráo (nghi rò rỉ hoặc vỡ ống)';
    }
    if (upper.includes('HEAVY_RAIN_FLOOD') || upper.includes('RAIN_FLOOD')) {
      return 'Mực nước tầng hầm dâng cao do mưa lớn';
    }
    if (upper.includes('SENSOR_ERROR')) {
      return 'Lỗi cảm biến đo mực nước';
    }
    if (raw.startsWith('{') || raw.includes('/') || /^[A-Z0-9_\-]+$/.test(raw)) {
      return 'Cảnh báo hệ thống cần kiểm tra';
    }
    return raw;
  };

  function updatePumpStatus(status) {
    const el = byId('pumpStatusValue');
    if (!el) return;
    const value = String(status || '').toUpperCase();
    el.textContent = ({ ON: 'ĐANG CHẠY', OFF: 'ĐANG TẮT' })[value] || 'CHƯA CÓ DỮ LIỆU';
    el.classList.toggle('pill-green', value === 'ON');
    el.classList.toggle('pill-gray', value !== 'ON');
  }

  function updateWaterLevel(data) {
    const unit = byId('waterLevelUnit');
    const value = data.water_level;
    setText('waterLevelValue', numberText(value));
    if (unit) unit.hidden = value === null || value === undefined;

    const risk = data.water_status || {
      label: 'CHƯA CÓ DỮ LIỆU',
      class: 'risk-neutral',
      detail: 'Đang chờ số đo mực nước từ cảm biến.'
    };
    const riskEl = byId('waterRiskValue');
    if (riskEl) {
      riskEl.textContent = risk.label || 'Chưa có dữ liệu';
      riskEl.className = 'water-risk-badge ' + (risk.class || 'risk-neutral');
    }
    setText('waterRiskDetail', risk.detail, 'Đang chờ số đo mực nước từ cảm biến.');

    const numeric = Number(value);
    const valid = value !== null && value !== undefined && value !== '' && Number.isFinite(numeric);
    const safeValue = valid ? Math.max(0, Math.min(100, numeric)) : 0;
    const progress = byId('waterLevelProgress');
    if (progress) {
      progress.style.width = safeValue + '%';
      progress.className = 'water-progress-fill ' + (risk.class || 'risk-neutral');
      progress.parentElement?.setAttribute('aria-valuenow', String(safeValue));
    }
    setText('waterThresholdNote', 'Ngưỡng bật bơm: ' + numberText(data.threshold_on ?? 80) + '%');
  }

  function updateKeepAlive(ka) {
    if (!ka || !byId('keepAlivePanel')) return;
    const brokerBadge = byId('brokerStatusBadge');
    if (brokerBadge) {
      brokerBadge.textContent = ka.broker_label || (ka.broker_online ? 'ONLINE' : 'OFFLINE');
      brokerBadge.className = 'status-pill ' + (ka.broker_online ? 'pill-green' : 'pill-red');
    }
    setText('brokerDetailText', ka.broker_detail, '—');

    const espBadge = byId('espStatusBadge');
    if (espBadge) {
      espBadge.textContent = ka.esp32_label || (ka.esp32_online ? 'ONLINE' : 'OFFLINE');
      espBadge.className = 'status-pill ' + (ka.esp32_online ? 'pill-green' : 'pill-red');
    }
    setText('espDetailText', ka.esp32_detail, '—');
    setText('espLastSeenValue', ka.last_seen, 'Chưa ghi nhận');
    setText('espLastSeenAgo', ka.last_seen_ago, 'Đang chờ Heartbeat');
    setText('espMetaValue', (ka.uptime_text || '—') + ' · ' + (ka.rssi_text || '—'), '— · —');
  }

  function updateOverview(data) {
    updateWaterLevel(data);
    setText('rainValue', weatherText(data.weather));
    updatePumpStatus(data.pump_status);
    setText('pumpModeValue', data.pump_mode, '—');
    setText('totalLogValue', data.total_logs ?? 0, '0');
    setText('sensorHealthValue', sensorHealthText(data.sensor_health), 'Chưa có dữ liệu');
    setText('alertValue', alertText(data.alert), 'Không có cảnh báo');
    setText('pumpTimeLabel', data.pump_activity_label, 'Hoạt động bơm gần nhất');
    setText('pumpTimeValue', data.pump_activity_time, 'Chưa ghi nhận');
    if (data.keep_alive) {
      updateKeepAlive(data.keep_alive);
    }
  }

  function updateChart(data) {
    const labels = Array.isArray(data.labels) ? data.labels : [];
    const values = Array.isArray(data.values) ? data.values : [];
    if (values.length === 0) {
      if (empty) {
        empty.hidden = false;
        empty.textContent = 'Chưa có dữ liệu mực nước để hiển thị.';
      }
      if (chart) { chart.destroy(); chart = null; }
      return;
    }
    if (empty) empty.hidden = true;
    if (typeof Chart === 'undefined') {
      if (empty) {
        empty.hidden = false;
        empty.textContent = 'Không tải được thư viện biểu đồ. Kiểm tra kết nối Internet rồi tải lại trang.';
      }
      if (!chartLibraryWarningShown) {
        console.warn('Chart.js chưa được tải.');
        chartLibraryWarningShown = true;
      }
      return;
    }
    if (!chart) {
      chart = new Chart(canvas, {
        type: 'line',
        data: { labels, datasets: [{
          label: 'Mực nước (%)', data: values,
          borderColor: '#1978f3', backgroundColor: 'rgba(25,120,243,.10)', borderWidth: 2,
          fill: true, tension: .3, pointRadius: 2, pointHoverRadius: 4
        }] },
        options: { responsive: true, maintainAspectRatio: false,
          plugins: { legend: { display: false }, tooltip: { mode: 'index', intersect: false } },
          scales: { y: { min: 0, max: 100, ticks: { callback: value => value + '%' }, grid: { color: '#edf1f5' } },
            x: { grid: { display: false }, ticks: { maxTicksLimit: 8, maxRotation: 0 } } } }
      });
    } else {
      chart.data.labels = labels;
      chart.data.datasets[0].data = values;
      chart.update('none');
    }
  }

  async function refreshOverview() {
    try {
      const response = await fetch('/api/overview', {
        headers: { 'Accept': 'application/json' }, cache: 'no-store'
      });
      if (!response.ok) throw new Error('Không lấy được dữ liệu tổng quan');
      const data = await response.json();
      // KPI, trạng thái cảm biến và đồ thị đều lấy từ một phản hồi MySQL thống nhất.
      updateOverview(data);
      updateChart(data);
    } catch (error) {
      console.warn(error);
      // Không phủ thông báo lỗi lên biểu đồ cũ nếu trước đó đã có dữ liệu.
      if (!chart && empty && empty.hidden) {
        empty.hidden = false;
        empty.textContent = 'Chưa kết nối được API dữ liệu tổng quan.';
      }
    }
  }

  refreshOverview();
  window.setInterval(refreshOverview, 5000);
})();
