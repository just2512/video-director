// Structured Grade v1-v4 execution: Basic + optional 1D/3D .cube LUT chain.
// One shared WebGL2 engine (or a CPU fallback) applies the exact same math in
// preview, Screening/look and offline frame capture. No second render path.
(function () {
  'use strict';

  const BASIC_DEFAULTS = Object.freeze({
    exposure_ev: 0, contrast: 1, temperature_shift: 0, tint_shift: 0, saturation: 1,
  });
  const BASIC_RANGES = {
    exposure_ev: [-5, 5], contrast: [0, 4], temperature_shift: [-100, 100],
    tint_shift: [-100, 100], saturation: [0, 4],
  };
  const V2_ONLY_DEFAULTS = Object.freeze({
    vibrance: 0, highlights: 0, shadows: 0, whites: 0, blacks: 0,
  });
  const V2_BASIC_DEFAULTS = Object.freeze({...BASIC_DEFAULTS, ...V2_ONLY_DEFAULTS});
  const V2_BASIC_RANGES = {
    ...BASIC_RANGES,
    vibrance: [-100, 100], highlights: [-100, 100], shadows: [-100, 100],
    whites: [-100, 100], blacks: [-100, 100],
  };
  const EXPOSURE_DOMAINS = ['display', 'linear'];
  const ASSET_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  const V3_TOP_LEVEL_KEYS = [
    'version', 'space', 'exposure_domain', 'basic', 'wheels', 'curves', 'hsl', 'lut',
  ];
  const V4_TOP_LEVEL_KEYS = [
    'version', 'space', 'exposure_domain', 'basic', 'wheels', 'curves', 'hsl', 'luts',
  ];
  const MAX_CHAIN_LUTS = 4;
  const MAX_GRADE_CHAIN_LENGTH = 64000;
  const WHEEL_CHANNELS = ['r', 'g', 'b', 'm'];
  const WHEEL_DEFAULTS = Object.freeze({
    lift: Object.freeze({ r: 0, g: 0, b: 0, m: 0 }),
    gamma: Object.freeze({ r: 1, g: 1, b: 1, m: 1 }),
    gain: Object.freeze({ r: 1, g: 1, b: 1, m: 1 }),
  });
  const WHEEL_RANGES = { lift: [-1, 1], gamma: [0.01, 4], gain: [0, 4] };
  const CURVE_NAMES = ['master', 'red', 'green', 'blue'];
  const HSL_BAND_NAMES = [
    'red', 'orange', 'yellow', 'green', 'cyan', 'blue', 'purple', 'magenta',
  ];
  const HSL_CENTERS = Object.freeze({
    red: 0, orange: 30, yellow: 60, green: 120, cyan: 180, blue: 240, purple: 270, magenta: 300,
  });
  const HSL_FIELD_NAMES = ['hue', 'saturation', 'lightness'];
  const HSL_FIELD_RANGES = { hue: [-180, 180], saturation: [-100, 100], lightness: [-100, 100] };
  const HSL_CURVE_KEYS = ['hue', 'saturation', 'lightness'];
  const HSL_CURVE_STRIDE = 20;
  const HSL_CURVE_COUNT = HSL_CURVE_KEYS.length;
  const HSL_CURVE_TOTAL = HSL_CURVE_STRIDE * HSL_CURVE_COUNT;

  function fail(code, message) {
    const error = new Error(message);
    error.code = code;
    return error;
  }
  function num(value, name, low, high) {
    if (typeof value === 'boolean' || !Number.isFinite(Number(value))) {
      throw fail('INVALID_GRADE', name + ' 必须是有限数字');
    }
    const number = Number(value);
    if (number < low || number > high) throw fail('INVALID_GRADE', name + ' 超出范围');
    return number;
  }
  function parseBasic(basicValue, defaults, ranges, requireAll) {
    if (basicValue === null || typeof basicValue !== 'object' || Array.isArray(basicValue)) {
      throw fail('INVALID_GRADE', 'basic 必须是对象');
    }
    for (const key of Object.keys(basicValue)) {
      if (!(key in defaults)) throw fail('INVALID_GRADE', '未知 basic 字段：' + key);
    }
    if (requireAll) {
      const missing = Object.keys(defaults).filter((key) => !(key in basicValue));
      if (missing.length) throw fail('INVALID_GRADE', 'basic 缺少字段：' + missing.join(','));
    }
    const basic = {};
    for (const key of Object.keys(defaults)) {
      basic[key] = num(basicValue[key] === undefined ? defaults[key] : basicValue[key],
        'basic.' + key, ranges[key][0], ranges[key][1]);
    }
    return basic;
  }
  function parseLut(lutValue) {
    if (lutValue == null) return null;
    if (typeof lutValue !== 'object' || Array.isArray(lutValue)) throw fail('INVALID_GRADE', 'lut 必须是对象或 null');
    for (const key of Object.keys(lutValue)) {
      if (!['asset_id', 'strength'].includes(key)) throw fail('INVALID_GRADE', '未知 lut 字段：' + key);
    }
    if (typeof lutValue.asset_id !== 'string' || !ASSET_ID.test(lutValue.asset_id)) {
      throw fail('INVALID_GRADE', 'lut.asset_id 无效');
    }
    return {
      asset_id: lutValue.asset_id,
      strength: num(lutValue.strength === undefined ? 1 : lutValue.strength,
        'lut.strength', 0, 1),
    };
  }
  function strictNum(value, name, low, high) {
    if (typeof value !== 'number' || !Number.isFinite(value)) {
      throw fail('INVALID_GRADE', name + ' 必须是有限数字');
    }
    if (value < low || value > high) throw fail('INVALID_GRADE', name + ' 超出范围');
    return value;
  }
  function strictObject(value, label, keys) {
    if (value === null || typeof value !== 'object' || Array.isArray(value)) {
      throw fail('INVALID_GRADE', label + ' 必须是对象');
    }
    for (const key of Object.keys(value)) {
      if (!keys.includes(key)) throw fail('INVALID_GRADE', '未知 ' + label + ' 字段：' + key);
    }
    for (const key of keys) {
      if (!Object.prototype.hasOwnProperty.call(value, key)) {
        throw fail('INVALID_GRADE', label + ' 缺少字段：' + key);
      }
    }
    return value;
  }
  function parseV3Basic(value) {
    const keys = Object.keys(V2_BASIC_DEFAULTS);
    const basic = strictObject(value, 'basic', keys);
    const result = {};
    for (const key of keys) {
      const range = V2_BASIC_RANGES[key];
      result[key] = strictNum(basic[key], 'basic.' + key, range[0], range[1]);
    }
    return result;
  }
  function parseV3Wheels(value) {
    const wheels = strictObject(value, 'wheels', ['lift', 'gamma', 'gain']);
    const result = {};
    for (const name of ['lift', 'gamma', 'gain']) {
      const wheel = strictObject(wheels[name], 'wheels.' + name, WHEEL_CHANNELS);
      const range = WHEEL_RANGES[name];
      result[name] = {};
      for (const channel of WHEEL_CHANNELS) {
        result[name][channel] = strictNum(wheel[channel],
          'wheels.' + name + '.' + channel, range[0], range[1]);
      }
    }
    return result;
  }
  function parseV3Curve(value, name) {
    if (!Array.isArray(value)) throw fail('INVALID_GRADE', 'curves.' + name + ' 必须是数组');
    if (value.length < 2 || value.length > 32) {
      throw fail('INVALID_GRADE', 'curves.' + name + ' 必须包含 2 到 32 个点');
    }
    const points = [];
    for (let index = 0; index < value.length; index += 1) {
      const point = value[index];
      const label = 'curves.' + name + '[' + index + ']';
      if (!Array.isArray(point) || point.length !== 2) {
        throw fail('INVALID_GRADE', label + ' 必须是两个数字的数组');
      }
      const x = strictNum(point[0], label + '.x', 0, 1);
      const y = strictNum(point[1], label + '.y', 0, 1);
      if (index > 0) {
        if (x <= points[index - 1][0]) throw fail('INVALID_GRADE', 'curves.' + name + ' x 必须严格递增');
        if (y < points[index - 1][1]) throw fail('INVALID_GRADE', 'curves.' + name + ' y 不能递减');
      }
      points.push([x, y]);
    }
    if (points[0][0] !== 0 || points[points.length - 1][0] !== 1) {
      throw fail('INVALID_GRADE', 'curves.' + name + ' 首尾 x 必须分别为 0 和 1');
    }
    return points;
  }
  function parseV3Curves(value) {
    const curves = strictObject(value, 'curves', CURVE_NAMES);
    const result = {};
    for (const name of CURVE_NAMES) result[name] = parseV3Curve(curves[name], name);
    return result;
  }
  function parseV3Hsl(value) {
    const hsl = strictObject(value, 'hsl', HSL_BAND_NAMES);
    const result = {};
    for (const band of HSL_BAND_NAMES) {
      const bandValue = strictObject(hsl[band], 'hsl.' + band, HSL_FIELD_NAMES);
      result[band] = {};
      for (const field of HSL_FIELD_NAMES) {
        const range = HSL_FIELD_RANGES[field];
        result[band][field] = strictNum(bandValue[field],
          'hsl.' + band + '.' + field, range[0], range[1]);
      }
    }
    return result;
  }
  function round6(value) {
    const rounded = Math.round(value * 1e6) / 1e6;
    return rounded === 0 ? 0 : rounded;
  }
  function parseV4Basic(value) {
    const basic = parseV3Basic(value);
    const result = {};
    for (const key of Object.keys(basic)) result[key] = round6(basic[key]);
    return result;
  }
  function parseV4Wheels(value) {
    const wheels = parseV3Wheels(value);
    const result = {};
    for (const name of ['lift', 'gamma', 'gain']) {
      result[name] = {};
      for (const channel of WHEEL_CHANNELS) {
        result[name][channel] = round6(wheels[name][channel]);
      }
    }
    return result;
  }
  function parseV4Curve(value, name) {
    const points = parseV3Curve(value, name);
    const rounded = points.map(([x, y]) => [round6(x), round6(y)]);
    for (let index = 1; index < rounded.length; index += 1) {
      if (rounded[index][0] <= rounded[index - 1][0]) {
        throw fail('INVALID_GRADE', 'curves.' + name + ' 四舍五入后 x 必须严格递增');
      }
      if (rounded[index][1] < rounded[index - 1][1]) {
        throw fail('INVALID_GRADE', 'curves.' + name + ' 四舍五入后 y 不能递减');
      }
    }
    if (rounded[0][0] !== 0 || rounded[rounded.length - 1][0] !== 1) {
      throw fail('INVALID_GRADE', 'curves.' + name + ' 首尾 x 必须分别为 0 和 1');
    }
    return rounded;
  }
  function parseV4Curves(value) {
    const curves = strictObject(value, 'curves', CURVE_NAMES);
    const result = {};
    for (const name of CURVE_NAMES) result[name] = parseV4Curve(curves[name], name);
    return result;
  }
  function parseV4Hsl(value) {
    const hsl = parseV3Hsl(value);
    const result = {};
    for (const band of HSL_BAND_NAMES) {
      result[band] = {};
      for (const field of HSL_FIELD_NAMES) {
        result[band][field] = round6(hsl[band][field]);
      }
    }
    return result;
  }
  function parseV4Luts(value) {
    if (!Array.isArray(value)) throw fail('INVALID_GRADE', 'luts 必须是数组');
    if (value.length > MAX_CHAIN_LUTS) {
      throw fail('INVALID_GRADE', 'luts 最多允许 ' + MAX_CHAIN_LUTS + ' 个 LUT');
    }
    const result = [];
    for (let index = 0; index < value.length; index += 1) {
      const item = value[index];
      const label = 'luts[' + index + ']';
      if (item === null || typeof item !== 'object' || Array.isArray(item)) {
        throw fail('INVALID_GRADE', label + ' 必须是对象');
      }
      for (const key of Object.keys(item)) {
        if (!['asset_id', 'strength'].includes(key)) {
          throw fail('INVALID_GRADE', '未知 ' + label + ' 字段：' + key);
        }
      }
      if (!Object.prototype.hasOwnProperty.call(item, 'asset_id')) {
        throw fail('INVALID_GRADE', label + ' 缺少字段：asset_id');
      }
      const assetId = item.asset_id;
      if (typeof assetId !== 'string' || /[\r\n]/.test(assetId) || !ASSET_ID.test(assetId)) {
        throw fail('INVALID_GRADE', label + '.asset_id 无效');
      }
      const strength = round6(item.strength === undefined ? 1
        : strictNum(item.strength, label + '.strength', 0, 1));
      if (strength === 0) continue;
      result.push({ asset_id: assetId, strength });
    }
    return result;
  }
  function parseV3Lut(value) {
    if (value === undefined || value === null) return null;
    if (typeof value !== 'object' || Array.isArray(value)) {
      throw fail('INVALID_GRADE', 'lut 必须是对象或 null');
    }
    for (const key of Object.keys(value)) {
      if (!['asset_id', 'strength'].includes(key)) throw fail('INVALID_GRADE', '未知 lut 字段：' + key);
    }
    if (typeof value.asset_id !== 'string' || !ASSET_ID.test(value.asset_id)) {
      throw fail('INVALID_GRADE', 'lut.asset_id 无效');
    }
    return {
      asset_id: value.asset_id,
      strength: value.strength === undefined ? 1
        : strictNum(value.strength, 'lut.strength', 0, 1),
    };
  }
  function parseGrade(text) {
    let value = text;
    const rawText = typeof text === 'string' ? text : null;
    if (typeof value === 'string') {
      if (!value) return null;
      try { value = JSON.parse(value); } catch (_) { throw fail('INVALID_GRADE', 'Grade 不是合法 JSON'); }
    }
    if (value == null) return null;
    if (typeof value !== 'object' || Array.isArray(value)) throw fail('INVALID_GRADE', 'Grade 必须是对象');
    const version = value.version;
    if (typeof version !== 'number' || (version !== 1 && version !== 2 && version !== 3 && version !== 4)) {
      throw fail('INVALID_GRADE', 'Grade version 必须是数字 1、2、3 或 4');
    }
    if (version === 4) {
      if (rawText !== null) {
        if (rawText.length > MAX_GRADE_CHAIN_LENGTH) throw fail('FIELD_TOO_LARGE', 'data-film-grade 太长');
        const literal = rawText.match(/"version"\s*:\s*(-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)/);
        if (literal && literal[1] !== '4') throw fail('INVALID_GRADE', 'Grade version 必须是整数 4');
      }
      for (const key of Object.keys(value)) {
        if (!V4_TOP_LEVEL_KEYS.includes(key)) throw fail('INVALID_GRADE', '未知 Grade 字段：' + key);
      }
      if (value.space !== undefined && value.space !== 'rec709') throw fail('INVALID_GRADE', '只支持 rec709');
      const domain = value.exposure_domain === undefined ? 'display' : value.exposure_domain;
      if (typeof domain !== 'string' || !EXPOSURE_DOMAINS.includes(domain)) {
        throw fail('INVALID_GRADE', 'exposure_domain 只支持 display 或 linear');
      }
      for (const section of ['basic', 'wheels', 'curves', 'hsl']) {
        if (!Object.prototype.hasOwnProperty.call(value, section)) {
          throw fail('INVALID_GRADE', 'Grade v4 缺少字段：' + section);
        }
      }
      if (!Object.prototype.hasOwnProperty.call(value, 'luts')) {
        throw fail('INVALID_GRADE', 'Grade v4 缺少字段：luts');
      }
      return {
        version: 4,
        space: 'rec709',
        exposure_domain: domain,
        basic: parseV4Basic(value.basic),
        wheels: parseV4Wheels(value.wheels),
        curves: parseV4Curves(value.curves),
        hsl: parseV4Hsl(value.hsl),
        luts: parseV4Luts(value.luts),
      };
    }
    if (version === 3) {
      for (const key of Object.keys(value)) {
        if (!V3_TOP_LEVEL_KEYS.includes(key)) throw fail('INVALID_GRADE', '未知 Grade 字段：' + key);
      }
      if (value.space !== undefined && value.space !== 'rec709') throw fail('INVALID_GRADE', '只支持 rec709');
      const domain = value.exposure_domain === undefined ? 'display' : value.exposure_domain;
      if (typeof domain !== 'string' || !EXPOSURE_DOMAINS.includes(domain)) {
        throw fail('INVALID_GRADE', 'exposure_domain 只支持 display 或 linear');
      }
      for (const section of ['basic', 'wheels', 'curves', 'hsl']) {
        if (!Object.prototype.hasOwnProperty.call(value, section)) {
          throw fail('INVALID_GRADE', 'Grade v3 缺少字段：' + section);
        }
      }
      return {
        version: 3,
        space: 'rec709',
        exposure_domain: domain,
        basic: parseV3Basic(value.basic),
        wheels: parseV3Wheels(value.wheels),
        curves: parseV3Curves(value.curves),
        hsl: parseV3Hsl(value.hsl),
        lut: parseV3Lut(value.lut),
      };
    }
    if (version === 2) {
      for (const key of Object.keys(value)) {
        if (!['version', 'space', 'exposure_domain', 'basic', 'lut'].includes(key)) {
          throw fail('INVALID_GRADE', '未知 Grade 字段：' + key);
        }
      }
      if (value.space !== undefined && value.space !== 'rec709') throw fail('INVALID_GRADE', '只支持 rec709');
      const domain = value.exposure_domain === undefined ? 'display' : value.exposure_domain;
      if (typeof domain !== 'string' || !EXPOSURE_DOMAINS.includes(domain)) {
        throw fail('INVALID_GRADE', 'exposure_domain 只支持 display 或 linear');
      }
      if (value.basic === undefined) throw fail('INVALID_GRADE', 'Grade v2 必须提供十项 basic');
      return {
        version: 2,
        space: 'rec709',
        exposure_domain: domain,
        basic: parseBasic(value.basic, V2_BASIC_DEFAULTS, V2_BASIC_RANGES, true),
        lut: parseLut(value.lut),
      };
    }
    for (const key of Object.keys(value)) {
      if (!['version', 'space', 'basic', 'lut'].includes(key)) throw fail('INVALID_GRADE', '未知 Grade 字段：' + key);
    }
    if (value.space !== undefined && value.space !== 'rec709') {
      throw fail('INVALID_GRADE', '只支持 rec709');
    }
    return {
      version: 1,
      space: 'rec709',
      basic: parseBasic(value.basic === undefined ? {} : value.basic, BASIC_DEFAULTS, BASIC_RANGES, false),
      lut: parseLut(value.lut),
    };
  }
  function isNeutral(grade) {
    if (!grade) return true;
    if (grade.version === 4) {
      if (grade.luts && grade.luts.length) return false;
    } else if (grade.lut) {
      return false;
    }
    if (grade.version === 3 || grade.version === 4) {
      if (!Object.keys(V2_BASIC_DEFAULTS).every(
        (key) => Math.abs(grade.basic[key] - V2_BASIC_DEFAULTS[key]) <= 1e-9)) return false;
      if (grade.exposure_domain !== 'display'
          && Math.abs(grade.basic.exposure_ev) > 1e-9) return false;
      for (const name of ['lift', 'gamma', 'gain']) {
        const defaults = WHEEL_DEFAULTS[name];
        if (!WHEEL_CHANNELS.every(
          (channel) => Math.abs(grade.wheels[name][channel] - defaults[channel]) <= 1e-9)) {
          return false;
        }
      }
      for (const name of CURVE_NAMES) {
        if (!grade.curves[name].every((point) => Math.abs(point[0] - point[1]) <= 1e-9)) {
          return false;
        }
      }
      for (const band of HSL_BAND_NAMES) {
        if (!HSL_FIELD_NAMES.every(
          (field) => Math.abs(grade.hsl[band][field]) <= 1e-9)) return false;
      }
      return true;
    }
    if (grade.version === 2) {
      if (grade.exposure_domain !== 'display') return false;
      return Object.keys(V2_BASIC_DEFAULTS).every(
        (key) => Math.abs(grade.basic[key] - V2_BASIC_DEFAULTS[key]) <= 1e-9);
    }
    return Object.keys(BASIC_DEFAULTS).every((key) => Math.abs(grade.basic[key] - BASIC_DEFAULTS[key]) <= 1e-9);
  }
  function parseCube(text) {
    if (typeof text !== 'string' || !text.trim()) throw fail('LUT_INVALID_FILE', 'LUT 为空');
    let size3d = null, size1d = null;
    let domainMin = [0, 0, 0], domainMax = [1, 1, 1];
    const rows = [];
    const lines = text.split(/\r?\n/);
    for (let index = 0; index < lines.length; index += 1) {
      const line = lines[index].split('#', 1)[0].replace(/^\s+|\s+$/g, '');
      if (!line) continue;
      const parts = line.split(/\s+/);
      const keyword = parts[0].toUpperCase();
      if (keyword === 'TITLE') continue;
      if (keyword === 'LUT_3D_SIZE' || keyword === 'LUT_1D_SIZE') {
        if (size3d !== null || size1d !== null || parts.length !== 2 || !/^\d+$/.test(parts[1])) {
          throw fail('LUT_INVALID_HEADER', 'LUT 尺寸声明无效或重复');
        }
        const size = Number(parts[1]);
        if (keyword === 'LUT_3D_SIZE') {
          if (size < 2 || size > 64) throw fail('LUT_INVALID_SIZE', '3D LUT 尺寸必须在 2..64');
          size3d = size;
        } else {
          if (size < 2 || size > 4096) throw fail('LUT_INVALID_SIZE', '1D LUT 尺寸必须在 2..4096');
          size1d = size;
        }
        continue;
      }
      if (keyword === 'DOMAIN_MIN' || keyword === 'DOMAIN_MAX') {
        if (parts.length !== 4) throw fail('LUT_INVALID_DOMAIN', keyword + ' 需要 3 个数字');
        const triple = parts.slice(1).map(Number);
        if (triple.some((item) => !Number.isFinite(item))) throw fail('LUT_INVALID_DOMAIN', keyword + ' 含非有限数字');
        if (keyword === 'DOMAIN_MIN') domainMin = triple; else domainMax = triple;
        continue;
      }
      if (keyword.startsWith('LUT_')) throw fail('LUT_UNSUPPORTED', '不支持的 LUT 头：' + keyword);
      if (size3d === null && size1d === null) throw fail('LUT_MISSING_SIZE', '缺少 LUT 尺寸');
      if (parts.length !== 3) throw fail('LUT_INVALID_ROW', '第 ' + (index + 1) + ' 行必须是 3 个数字');
      const triple = parts.map(Number);
      if (triple.some((item) => !Number.isFinite(item))) throw fail('LUT_NON_FINITE', 'LUT 含非有限数字');
      // DOMAIN_MIN/MAX bound the sampled input coordinates, not the output rows,
      // so a valid LUT may emit 0..1 while its domain is e.g. 0.25..0.75.
      rows.push(triple[0], triple[1], triple[2]);
    }
    if (size3d === null && size1d === null) throw fail('LUT_MISSING_SIZE', '缺少 LUT 尺寸');
    const kind = size3d !== null ? '3d' : '1d';
    const size = kind === '3d' ? size3d : size1d;
    const expected = kind === '3d' ? size * size * size : size;
    if (rows.length / 3 !== expected) {
      throw fail('LUT_ROW_COUNT_MISMATCH', kind + ' LUT 需要 ' + expected + ' 行，实际 ' + rows.length / 3 + ' 行');
    }
    for (let axis = 0; axis < 3; axis += 1) {
      if (!(domainMin[axis] < domainMax[axis])) {
        throw fail('LUT_INVALID_DOMAIN', 'DOMAIN_MIN 必须小于 DOMAIN_MAX');
      }
    }
    return {
      kind, size, domainMin, domainMax, data: new Float32Array(rows),
    };
  }

  function clamp01(value) { return Math.max(0, Math.min(1, value)); }
  function srgbToLinear(value) {
    const c = clamp01(value);
    return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  }
  function linearToSrgb(value) {
    const c = clamp01(value);
    return c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(c, 1 / 2.4) - 0.055;
  }
  function toneOffset(luma, basic) {
    const blacks = Math.max(0, 1 - luma / 0.25);
    const shadows = Math.max(0, 1 - Math.abs(luma - 0.25) / 0.25);
    const highlights = Math.max(0, 1 - Math.abs(luma - 0.75) / 0.25);
    const whites = Math.max(0, 1 - (1 - luma) / 0.25);
    return (basic.blacks / 100) * 0.30 * blacks
      + (basic.shadows / 100) * 0.25 * shadows
      + (basic.highlights / 100) * 0.25 * highlights
      + (basic.whites / 100) * 0.30 * whites;
  }
  function applyBasic(r, g, b, basic, options) {
    const v2 = !!(options && (options.version === 2 || options.version === 3 || options.version === 4));
    const linear = v2 && options.exposure_domain === 'linear';
    const exposure = Math.pow(2, basic.exposure_ev);
    let rr, gg, bb;
    if (linear) {
      rr = linearToSrgb(srgbToLinear(r) * exposure);
      gg = linearToSrgb(srgbToLinear(g) * exposure);
      bb = linearToSrgb(srgbToLinear(b) * exposure);
    } else {
      rr = r * exposure; gg = g * exposure; bb = b * exposure;
    }
    const temp = basic.temperature_shift / 100, tint = basic.tint_shift / 100;
    rr *= 1 + 0.2 * temp; bb *= 1 - 0.2 * temp;
    gg *= 1 + 0.1 * tint; rr *= 1 - 0.05 * tint; bb *= 1 - 0.05 * tint;
    rr = (rr - 0.5) * basic.contrast + 0.5;
    gg = (gg - 0.5) * basic.contrast + 0.5;
    bb = (bb - 0.5) * basic.contrast + 0.5;
    if (v2) {
      let luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb;
      const offset = toneOffset(luma, basic);
      rr += offset; gg += offset; bb += offset;
      luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb;
      rr = luma + (rr - luma) * basic.saturation;
      gg = luma + (gg - luma) * basic.saturation;
      bb = luma + (bb - luma) * basic.saturation;
      const chroma = Math.max(rr, gg, bb) - Math.min(rr, gg, bb);
      const scale = Math.max(0, Math.min(2,
        1 + (basic.vibrance / 100) * 0.75 * (1 - clamp01(chroma))));
      luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb;
      rr = luma + (rr - luma) * scale;
      gg = luma + (gg - luma) * scale;
      bb = luma + (bb - luma) * scale;
      return [rr, gg, bb];
    }
    const luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb;
    rr = luma + (rr - luma) * basic.saturation;
    gg = luma + (gg - luma) * basic.saturation;
    bb = luma + (bb - luma) * basic.saturation;
    return [rr, gg, bb];
  }
  function modValue(value, modulus) {
    const result = value % modulus;
    return result < 0 ? result + modulus : result;
  }
  function applyWheels(r, g, b, wheels) {
    const values = { r, g, b };
    const out = {};
    for (const channel of ['r', 'g', 'b']) {
      const lift = wheels.lift[channel] + wheels.lift.m;
      const gexp = Math.max(0.01, Math.min(16, wheels.gamma[channel] * wheels.gamma.m));
      const gain = wheels.gain[channel] * wheels.gain.m;
      let c = values[channel] + lift;
      c = Math.pow(Math.max(c, 0), 1 / gexp);
      c = clamp01(c * gain);
      out[channel] = c;
    }
    return [out.r, out.g, out.b];
  }
  function evalCurve(points, x) {
    const value = clamp01(x);
    if (value <= points[0][0]) return clamp01(points[0][1]);
    for (let index = 1; index < points.length; index += 1) {
      if (value <= points[index][0]) {
        const x0 = points[index - 1][0], y0 = points[index - 1][1];
        const x1 = points[index][0], y1 = points[index][1];
        const span = x1 - x0;
        const t = span > 0 ? (value - x0) / span : 0;
        return clamp01(y0 + (y1 - y0) * t);
      }
    }
    return clamp01(points[points.length - 1][1]);
  }
  function applyCurves(r, g, b, curves) {
    return [
      evalCurve(curves.master, evalCurve(curves.red, clamp01(r))),
      evalCurve(curves.master, evalCurve(curves.green, clamp01(g))),
      evalCurve(curves.master, evalCurve(curves.blue, clamp01(b))),
    ];
  }
  function rgbToHsl(r, g, b) {
    const max = Math.max(r, g, b), min = Math.min(r, g, b);
    const delta = max - min;
    const l = (max + min) / 2;
    let h = 0, s = 0;
    if (delta > 0) {
      s = l <= 0.5
        ? delta / Math.max(max + min, 1e-10)
        : delta / Math.max(2 - max - min, 1e-10);
      if (max === r) h = modValue((g - b) / delta, 6);
      else if (max === g) h = (b - r) / delta + 2;
      else h = (r - g) / delta + 4;
      h *= 60;
      if (h < 0) h += 360;
    }
    return [h, s, l];
  }
  function hslToRgb(h, s, l) {
    const hue = modValue(h, 360);
    const c = (1 - Math.abs(2 * l - 1)) * s;
    const hp = hue / 60;
    const x = c * (1 - Math.abs(modValue(hp, 2) - 1));
    let r = 0, g = 0, b = 0;
    if (hp < 1) { r = c; g = x; }
    else if (hp < 2) { r = x; g = c; }
    else if (hp < 3) { g = c; b = x; }
    else if (hp < 4) { g = x; b = c; }
    else if (hp < 5) { r = x; b = c; }
    else { r = c; b = x; }
    const m = l - c / 2;
    return [clamp01(r + m), clamp01(g + m), clamp01(b + m)];
  }
  // Periodic quadratic B-spline influence curves through the eight HSL band
  // anchors (OpenColorIO GradingHueCurve / OpenFilm bspline.mjs). Fitted once on
  // the CPU; the CPU path and the WebGL2 shader evaluate the same fitted knots
  // and coefficients.
  const hslFround = Math.fround;

  function prepHslCurveData(points) {
    const n = points.length;
    const out = points.map(([x, y]) => {
      if (x < 0) return [hslFround(x + 1), y];
      if (x >= 1) return [hslFround(x - 1), y];
      return [x, y];
    });
    for (let i = 0; i < n; i += 1) {
      let min = i;
      for (let j = i + 1; j < n; j += 1) {
        if (out[j][0] < out[min][0]) min = j;
      }
      const swap = out[i];
      out[i] = out[min];
      out[min] = swap;
    }
    const tol = hslFround(2e-3);
    const xSpan = hslFround(out[n - 1][0] - out[0][0]);
    for (let i = 1; i < n; i += 1) {
      const minGap = hslFround(xSpan * tol);
      if (hslFround(out[i][0] - out[i - 1][0]) < minGap) {
        out[i][0] = hslFround(out[i - 1][0] + minGap);
      }
    }
    const last = out[n - 1];
    out.unshift([hslFround(last[0] - 1), last[1]]);
    const first = out[1];
    out.push([hslFround(first[0] + 1), first[1]]);
    return out;
  }

  function estimateHslSlopes(pts) {
    const n = pts.length;
    const secantSlope = [];
    for (let i = 0; i < n - 1; i += 1) {
      const dx = hslFround(pts[i + 1][0] - pts[i][0]);
      const dy = hslFround(pts[i + 1][1] - pts[i][1]);
      secantSlope.push(hslFround(dy / dx));
    }
    if (n === 2) return [secantSlope[0], secantSlope[0]];
    const slopes = [0];
    for (let i = 1; i < n - 1; i += 1) {
      const denom = hslFround(secantSlope[i] + secantSlope[i - 1]);
      const d = Math.abs(denom) < hslFround(1e-3)
        ? (denom < 0 ? hslFround(-1e-3) : hslFround(1e-3)) : denom;
      let s = hslFround(hslFround(hslFround(2 * secantSlope[i]) * secantSlope[i - 1]) / d);
      if (hslFround(secantSlope[i] * secantSlope[i - 1]) <= 0) s = 0;
      slopes.push(s);
    }
    slopes.push(hslFround(0.5 * hslFround(hslFround(3 * secantSlope[n - 2]) - slopes[n - 2])));
    slopes[0] = hslFround(0.5 * hslFround(hslFround(3 * secantSlope[0]) - slopes[1]));
    for (let i = 0; i < n - 1; i += 1) {
      let k = hslFround(0.2);
      if (Math.abs(slopes[i]) > Math.abs(slopes[i + 1])) k = hslFround(1 - k);
      const mNearMin = hslFround(slopes[i] + hslFround(k * hslFround(slopes[i + 1] - slopes[i])));
      let scale = 1;
      if (mNearMin !== 0) {
        scale = hslFround(hslFround(hslFround(0.75 * 2) * secantSlope[i]) / mNearMin);
      }
      if (scale < 1) {
        slopes[i] = hslFround(scale * slopes[i]);
        slopes[i + 1] = hslFround(scale * slopes[i + 1]);
      }
    }
    slopes[0] = slopes[n - 2];
    slopes[n - 1] = slopes[1];
    return slopes;
  }

  function calcHslKsi(i, pts, slopes) {
    const [x0, y0] = pts[i];
    const [x1, y1] = pts[i + 1];
    const k = hslFround(0.2);
    const dx = hslFround(x1 - x0);
    let secant = hslFround(hslFround(y1 - y0) / dx);
    let m0 = slopes[i];
    let m1 = slopes[i + 1];
    if (secant < 0) {
      m0 = -slopes[i];
      m1 = -slopes[i + 1];
      secant = -secant;
    }
    const xMid = hslFround(x0 + hslFround(0.5 * dx));
    const leftBnd = hslFround(x0 + hslFround(dx * k));
    const rightBnd = hslFround(x1 - hslFround(dx * k));
    let topBnd = leftBnd;
    let bottomBnd = rightBnd;
    let mMin = m0;
    let mMax = m1;
    if (m0 > m1) {
      mMax = m0;
      mMin = m1;
      topBnd = rightBnd;
      bottomBnd = leftBnd;
    }
    const dm = hslFround(mMax - mMin);
    const b = hslFround(1 - hslFround(0.5 * k));
    const bHigh = hslFround(mMin + hslFround(b * dm));
    const bLow = hslFround(mMin + hslFround(hslFround(1 - b) * dm));
    const bbb = hslFround(mMax * 4);
    const bb = hslFround(mMax * hslFround(1.1));
    const mRelDiff = hslFround(dm / Math.max(hslFround(0.01), mMax));
    const alpha = Math.max(0, Math.min(hslFround(hslFround(mRelDiff - hslFround(0.05))
      / hslFround(hslFround(0.75) - hslFround(0.05))), 1));
    topBnd = hslFround(xMid + hslFround(alpha * hslFround(topBnd - xMid)));
    bottomBnd = hslFround(xMid + hslFround(alpha * hslFround(bottomBnd - xMid)));
    if (secant >= bbb) return xMid;
    if (secant > bb) {
      return hslFround(topBnd + hslFround(hslFround(hslFround(secant - bb) / hslFround(bbb - bb))
        * hslFround(xMid - topBnd)));
    }
    if (secant >= bHigh) return topBnd;
    if (secant > bLow && bHigh !== bLow) {
      return hslFround(bottomBnd + hslFround(hslFround(hslFround(secant - bLow)
        / hslFround(bHigh - bLow)) * hslFround(topBnd - bottomBnd)));
    }
    return bottomBnd;
  }

  function fitHslPeriodicCurve(points, identity) {
    if (points.length < 2 || points.every((point) => point[1] === identity)) return null;
    const pts = prepHslCurveData(points);
    const slopes = estimateHslSlopes(pts);
    const fit = { knots: [pts[0][0]], A: [], B: [], C: [] };
    for (let i = 0; i < pts.length - 1; i += 1) {
      const [x0, y0] = pts[i];
      const [x1, y1] = pts[i + 1];
      const dx = hslFround(x1 - x0);
      const secant = hslFround(hslFround(y1 - y0) / dx);
      if (Math.abs(hslFround(hslFround(slopes[i] + slopes[i + 1])
        - hslFround(2 * secant))) <= hslFround(1e-5)) {
        fit.C.push(y0);
        fit.B.push(slopes[i]);
        fit.A.push(hslFround(hslFround(0.5 * hslFround(slopes[i + 1] - slopes[i])) / dx));
      } else {
        const ksi = calcHslKsi(i, pts, slopes);
        const mBar = hslFround(hslFround(hslFround(2 * secant) - slopes[i + 1])
          + hslFround(hslFround(hslFround(slopes[i + 1] - slopes[i]) * hslFround(ksi - x0))
            / hslFround(x1 - x0)));
        const eta = hslFround(hslFround(mBar - slopes[i]) / hslFround(ksi - x0));
        const start = hslFround(y0 + hslFround(slopes[i] * hslFround(ksi - x0)));
        fit.C.push(y0);
        fit.B.push(slopes[i]);
        fit.A.push(hslFround(0.5 * eta));
        fit.C.push(hslFround(start + hslFround(hslFround(hslFround(0.5 * eta) * hslFround(ksi - x0))
          * hslFround(ksi - x0))));
        fit.B.push(mBar);
        fit.A.push(hslFround(hslFround(0.5 * hslFround(slopes[i + 1] - mBar))
          / hslFround(x1 - ksi)));
        fit.knots.push(ksi);
      }
      fit.knots.push(x1);
    }
    return fit;
  }

  function hslIdentityFit(identity) {
    return { knots: [0, 1], A: [0], B: [0], C: [identity] };
  }

  function prepareHslCurves(hsl) {
    const points = (valueOf) => HSL_BAND_NAMES.map((name) => [
      HSL_CENTERS[name] / 360,
      valueOf(hsl[name]),
    ]);
    return {
      hue: fitHslPeriodicCurve(points((band) => band.hue / 360), 0) || hslIdentityFit(0),
      saturation: fitHslPeriodicCurve(points((band) => 1 + band.saturation / 100), 1)
        || hslIdentityFit(1),
      lightness: fitHslPeriodicCurve(points((band) => band.lightness / 100), 0)
        || hslIdentityFit(0),
    };
  }

  function evalHslSpline(fit, x) {
    const { knots, A, B, C } = fit;
    const n = A.length;
    const last = knots.length - 1;
    if (x <= knots[0]) return (x - knots[0]) * B[0] + C[0];
    if (x >= knots[last]) {
      const t = knots[last] - knots[last - 1];
      const slope = 2 * A[n - 1] * t + B[n - 1];
      const offs = (A[n - 1] * t + B[n - 1]) * t + C[n - 1];
      return (x - knots[last]) * slope + offs;
    }
    let i = 0;
    while (i < last - 1 && !(x < knots[i + 1])) i += 1;
    const t = x - knots[i];
    return (A[i] * t + B[i]) * t + C[i];
  }

  function applyHsl(r, g, b, fits) {
    if (Math.max(r, g, b) - Math.min(r, g, b) <= 1e-10) return [r, g, b];
    let [h, s, l] = rgbToHsl(r, g, b);
    const x = h / 360;
    h = modValue(h + evalHslSpline(fits.hue, x) * 360, 360);
    s = clamp01(s * Math.max(0, evalHslSpline(fits.saturation, x)));
    l = clamp01(l + evalHslSpline(fits.lightness, x));
    return hslToRgb(h, s, l);
  }
  function applyGradeV3(r, g, b, grade, hslFits) {
    const wheeled = applyWheels(r, g, b, grade.wheels);
    const curved = applyCurves(wheeled[0], wheeled[1], wheeled[2], grade.curves);
    return applyHsl(curved[0], curved[1], curved[2], hslFits);
  }
  function lerp(a, b, t) { return a + (b - a) * t; }
  function sample1d(lut, value, channel) {
    const span = Math.max(lut.domainMax[channel] - lut.domainMin[channel], 1e-6);
    const normalized = Math.max(0, Math.min(1, (value - lut.domainMin[channel]) / span));
    const position = normalized * (lut.size - 1);
    const low = Math.floor(position), high = Math.min(lut.size - 1, low + 1);
    const t = position - low;
    return lerp(lut.data[low * 3 + channel], lut.data[high * 3 + channel], t);
  }
  function sample3d(lut, r, g, b) {
    const span = [lut.domainMax[0] - lut.domainMin[0], lut.domainMax[1] - lut.domainMin[1],
      lut.domainMax[2] - lut.domainMin[2]];
    const tr = Math.max(0, Math.min(1, (r - lut.domainMin[0]) / Math.max(span[0], 1e-6)));
    const tg = Math.max(0, Math.min(1, (g - lut.domainMin[1]) / Math.max(span[1], 1e-6)));
    const tb = Math.max(0, Math.min(1, (b - lut.domainMin[2]) / Math.max(span[2], 1e-6)));
    const size = lut.size;
    const pr = tr * (size - 1), pg = tg * (size - 1), pb = tb * (size - 1);
    const r0 = Math.floor(pr), g0 = Math.floor(pg), b0 = Math.floor(pb);
    const r1 = Math.min(size - 1, r0 + 1), g1 = Math.min(size - 1, g0 + 1), b1 = Math.min(size - 1, b0 + 1);
    const fr = pr - r0, fg = pg - g0, fb = pb - b0;
    const out = [0, 0, 0];
    for (let channel = 0; channel < 3; channel += 1) {
      const index = (b, g, r) => ((b * size + g) * size + r) * 3 + channel;
      const c000 = lut.data[index(b0, g0, r0)], c100 = lut.data[index(b0, g0, r1)];
      const c010 = lut.data[index(b0, g1, r0)], c110 = lut.data[index(b0, g1, r1)];
      const c001 = lut.data[index(b1, g0, r0)], c101 = lut.data[index(b1, g0, r1)];
      const c011 = lut.data[index(b1, g1, r0)], c111 = lut.data[index(b1, g1, r1)];
      const c00 = lerp(c000, c100, fr), c10 = lerp(c010, c110, fr);
      const c01 = lerp(c001, c101, fr), c11 = lerp(c011, c111, fr);
      out[channel] = lerp(lerp(c00, c10, fg), lerp(c01, c11, fg), fb);
    }
    return out;
  }

  function resolveEngineLuts(grade, lut) {
    if (grade.version === 4) {
      const required = Array.isArray(grade.luts) ? grade.luts.length : 0;
      if (required === 0) return [];
      if (!Array.isArray(lut) || lut.length !== required) {
        throw fail('GRADE_LUT_MISSING', 'Grade v4 LUT 链不完整');
      }
      return lut.map((item, index) => {
        if (!item) throw fail('GRADE_LUT_MISSING', 'Grade v4 LUT 链不完整');
        return { lut: item, strength: grade.luts[index].strength };
      });
    }
    if (!lut || Array.isArray(lut)) return [];
    return [{ lut, strength: grade.lut ? grade.lut.strength : 1 }];
  }

  function createEngine() {
    let gl = null, canvas = null, program = null, uniforms = {}, sourceTex = null;
    const lutSlotState = [];
    let disabled = false;

    function initGl() {
      if (gl || disabled) return gl;
      canvas = document.createElement('canvas');
      canvas.width = 1; canvas.height = 1;
      try {
        gl = canvas.getContext('webgl2', {
          antialias: false, alpha: true, depth: false, stencil: false,
          premultipliedAlpha: false, preserveDrawingBuffer: false,
        });
      } catch (_) { gl = null; }
      if (!gl) { disabled = true; return null; }
      const vertex = `#version 300 es
      in vec2 aPos; out vec2 vUv;
      void main(){ vUv = aPos * 0.5 + 0.5; gl_Position = vec4(aPos, 0.0, 1.0); }`;
      const fragment = `#version 300 es
      precision highp float;
      precision highp int;
      in vec2 vUv; out vec4 outColor;
      uniform sampler2D uSource;
      uniform float uExposure, uContrast, uSaturation, uTemp, uTint;
      uniform float uVibrance, uHighlights, uShadows, uWhites, uBlacks;
      uniform float uGradeV2, uLinearExposure, uGradeV3;
      uniform int uLutKind[4];
      uniform float uLutStrength[4], uLutSize[4];
      uniform sampler3D uLut3D0; uniform sampler3D uLut3D1;
      uniform sampler3D uLut3D2; uniform sampler3D uLut3D3;
      uniform sampler2D uLut2D0; uniform sampler2D uLut2D1;
      uniform sampler2D uLut2D2; uniform sampler2D uLut2D3;
      uniform vec3 uDomainMin[4], uDomainMax[4];
      uniform vec4 uLift, uGamma, uGain;
      uniform vec4 uCurvePts[64];
      uniform int uCurveCount[4];
      uniform float uHslKnots[60];
      uniform float uHslA[60];
      uniform float uHslB[60];
      uniform float uHslC[60];
      uniform int uHslCount[3];
      float srgbToLinear(float c){
        c = clamp(c, 0.0, 1.0);
        return c <= 0.04045 ? c / 12.92 : pow((c + 0.055) / 1.055, 2.4);
      }
      float linearToSrgb(float c){
        c = clamp(c, 0.0, 1.0);
        return c <= 0.0031308 ? 12.92 * c : 1.055 * pow(c, 1.0 / 2.4) - 0.055;
      }
      float toneTri(float l, float center){ return max(0.0, 1.0 - abs(l - center) / 0.25); }
      vec3 basic(vec3 c){
        float e = pow(2.0, uExposure);
        if (uLinearExposure > 0.5) {
          c = vec3(linearToSrgb(srgbToLinear(c.r) * e),
                   linearToSrgb(srgbToLinear(c.g) * e),
                   linearToSrgb(srgbToLinear(c.b) * e));
        } else {
          c *= e;
        }
        c.r *= 1.0 + 0.2 * uTemp; c.b *= 1.0 - 0.2 * uTemp;
        c.g *= 1.0 + 0.1 * uTint; c.r *= 1.0 - 0.05 * uTint; c.b *= 1.0 - 0.05 * uTint;
        c = (c - 0.5) * uContrast + 0.5;
        if (uGradeV2 > 0.5) {
          float luma = dot(c, vec3(0.2126, 0.7152, 0.0722));
          float offset = (uBlacks / 100.0) * 0.30 * max(0.0, 1.0 - luma / 0.25)
            + (uShadows / 100.0) * 0.25 * toneTri(luma, 0.25)
            + (uHighlights / 100.0) * 0.25 * toneTri(luma, 0.75)
            + (uWhites / 100.0) * 0.30 * max(0.0, 1.0 - (1.0 - luma) / 0.25);
          c += vec3(offset);
          luma = dot(c, vec3(0.2126, 0.7152, 0.0722));
          c = vec3(luma) + (c - vec3(luma)) * uSaturation;
          float chroma = max(max(c.r, c.g), c.b) - min(min(c.r, c.g), c.b);
          float vibrance = clamp(1.0 + (uVibrance / 100.0) * 0.75
            * (1.0 - clamp(chroma, 0.0, 1.0)), 0.0, 2.0);
          luma = dot(c, vec3(0.2126, 0.7152, 0.0722));
          c = vec3(luma) + (c - vec3(luma)) * vibrance;
          return c;
        }
        float luma = dot(c, vec3(0.2126, 0.7152, 0.0722));
        return vec3(luma) + (c - vec3(luma)) * uSaturation;
      }
      vec3 sampleLutAt(int slot, vec3 c){
        vec3 span = max(uDomainMax[slot] - uDomainMin[slot], vec3(1e-6));
        vec3 t = clamp((c - uDomainMin[slot]) / span, 0.0, 1.0);
        int kind = uLutKind[slot];
        float size = uLutSize[slot];
        vec3 sampled = c;
        if (slot == 0) {
          if (kind == 2) sampled = texture(uLut3D0, (t * (size - 1.0) + 0.5) / size).rgb;
          else sampled = vec3(
            texture(uLut2D0, vec2((t.r * (size - 1.0) + 0.5) / size, 0.5)).r,
            texture(uLut2D0, vec2((t.g * (size - 1.0) + 0.5) / size, 0.5)).g,
            texture(uLut2D0, vec2((t.b * (size - 1.0) + 0.5) / size, 0.5)).b);
        } else if (slot == 1) {
          if (kind == 2) sampled = texture(uLut3D1, (t * (size - 1.0) + 0.5) / size).rgb;
          else sampled = vec3(
            texture(uLut2D1, vec2((t.r * (size - 1.0) + 0.5) / size, 0.5)).r,
            texture(uLut2D1, vec2((t.g * (size - 1.0) + 0.5) / size, 0.5)).g,
            texture(uLut2D1, vec2((t.b * (size - 1.0) + 0.5) / size, 0.5)).b);
        } else if (slot == 2) {
          if (kind == 2) sampled = texture(uLut3D2, (t * (size - 1.0) + 0.5) / size).rgb;
          else sampled = vec3(
            texture(uLut2D2, vec2((t.r * (size - 1.0) + 0.5) / size, 0.5)).r,
            texture(uLut2D2, vec2((t.g * (size - 1.0) + 0.5) / size, 0.5)).g,
            texture(uLut2D2, vec2((t.b * (size - 1.0) + 0.5) / size, 0.5)).b);
        } else {
          if (kind == 2) sampled = texture(uLut3D3, (t * (size - 1.0) + 0.5) / size).rgb;
          else sampled = vec3(
            texture(uLut2D3, vec2((t.r * (size - 1.0) + 0.5) / size, 0.5)).r,
            texture(uLut2D3, vec2((t.g * (size - 1.0) + 0.5) / size, 0.5)).g,
            texture(uLut2D3, vec2((t.b * (size - 1.0) + 0.5) / size, 0.5)).b);
        }
        return mix(c, sampled, uLutStrength[slot]);
      }
      vec3 applyWheels(vec3 c){
        vec3 lifted = c + uLift.rgb + vec3(uLift.a);
        vec3 gexp = clamp(uGamma.rgb * uGamma.a, 0.01, 16.0);
        vec3 gammaCorrected = pow(max(lifted, vec3(0.0)), 1.0 / gexp);
        return clamp(gammaCorrected * (uGain.rgb * uGain.a), 0.0, 1.0);
      }
      vec2 curvePoint(int curve, int index){
        vec4 slot = uCurvePts[curve * 16 + index / 2];
        return (index % 2 == 0) ? slot.xy : slot.zw;
      }
      float evalCurve(int curve, float x){
        x = clamp(x, 0.0, 1.0);
        int count = uCurveCount[curve];
        vec2 prev = curvePoint(curve, 0);
        if (x <= prev.x) return clamp(prev.y, 0.0, 1.0);
        for (int i = 1; i < 32; i++) {
          if (i >= count) break;
          vec2 cur = curvePoint(curve, i);
          if (x <= cur.x) {
            float span = cur.x - prev.x;
            float t = span > 0.0 ? (x - prev.x) / span : 0.0;
            return clamp(prev.y + (cur.y - prev.y) * t, 0.0, 1.0);
          }
          prev = cur;
        }
        return clamp(prev.y, 0.0, 1.0);
      }
      vec3 applyCurves(vec3 c){
        vec3 clamped = clamp(c, 0.0, 1.0);
        vec3 curved = vec3(
          evalCurve(0, evalCurve(1, clamped.r)),
          evalCurve(0, evalCurve(2, clamped.g)),
          evalCurve(0, evalCurve(3, clamped.b)));
        return clamp(curved, 0.0, 1.0);
      }
      vec3 rgb2hsl(vec3 c){
        float mx = max(max(c.r, c.g), c.b);
        float mn = min(min(c.r, c.g), c.b);
        float delta = mx - mn;
        float l = (mx + mn) * 0.5;
        float h = 0.0, s = 0.0;
        if (delta > 0.0) {
          s = l <= 0.5 ? delta / max(mx + mn, 1e-10) : delta / max(2.0 - mx - mn, 1e-10);
          if (mx == c.r) h = mod((c.g - c.b) / delta, 6.0);
          else if (mx == c.g) h = (c.b - c.r) / delta + 2.0;
          else h = (c.r - c.g) / delta + 4.0;
          h *= 60.0;
          if (h < 0.0) h += 360.0;
        }
        return vec3(h, s, l);
      }
      vec3 hsl2rgb(vec3 hsl){
        float hue = mod(hsl.x, 360.0);
        float s = hsl.y, l = hsl.z;
        float c = (1.0 - abs(2.0 * l - 1.0)) * s;
        float hp = hue / 60.0;
        float x = c * (1.0 - abs(mod(hp, 2.0) - 1.0));
        vec3 rgb;
        if (hp < 1.0) rgb = vec3(c, x, 0.0);
        else if (hp < 2.0) rgb = vec3(x, c, 0.0);
        else if (hp < 3.0) rgb = vec3(0.0, c, x);
        else if (hp < 4.0) rgb = vec3(0.0, x, c);
        else if (hp < 5.0) rgb = vec3(x, 0.0, c);
        else rgb = vec3(c, 0.0, x);
        float m = l - c * 0.5;
        return clamp(rgb + vec3(m), 0.0, 1.0);
      }
      float evalHslCurve(int curve, float x){
        int base = curve * 20;
        int count = uHslCount[curve];
        if (x <= uHslKnots[base]) {
          return (x - uHslKnots[base]) * uHslB[base] + uHslC[base];
        }
        int last = count;
        float kLast = uHslKnots[base + last];
        if (x >= kLast) {
          int seg = last - 1;
          float t = kLast - uHslKnots[base + seg];
          float slope = 2.0 * uHslA[base + seg] * t + uHslB[base + seg];
          float offs = (uHslA[base + seg] * t + uHslB[base + seg]) * t + uHslC[base + seg];
          return (x - kLast) * slope + offs;
        }
        int seg = 0;
        for (int j = 0; j < 20; j++) {
          if (j >= count - 1) break;
          if (!(x < uHslKnots[base + j + 1])) seg = j + 1;
          else break;
        }
        float t = x - uHslKnots[base + seg];
        return (uHslA[base + seg] * t + uHslB[base + seg]) * t + uHslC[base + seg];
      }
      vec3 applyHsl(vec3 c){
        float mx = max(max(c.r, c.g), c.b);
        float mn = min(min(c.r, c.g), c.b);
        if (mx - mn <= 1e-10) return c;
        vec3 hsl = rgb2hsl(c);
        float x = hsl.x / 360.0;
        float hueDelta = evalHslCurve(0, x);
        float satGain = max(0.0, evalHslCurve(1, x));
        float lightDelta = evalHslCurve(2, x);
        float h = mod(hsl.x + hueDelta * 360.0, 360.0);
        float s = clamp(hsl.y * satGain, 0.0, 1.0);
        float l = clamp(hsl.z + lightDelta, 0.0, 1.0);
        return hsl2rgb(vec3(h, s, l));
      }
      void main(){
        vec4 source = texture(uSource, vUv);
        vec3 c = basic(source.rgb);
        if (uGradeV3 > 0.5) {
          c = applyWheels(c);
          c = applyCurves(c);
          c = applyHsl(c);
        }
        if (uLutKind[0] > 0) c = sampleLutAt(0, c);
        if (uLutKind[1] > 0) c = sampleLutAt(1, c);
        if (uLutKind[2] > 0) c = sampleLutAt(2, c);
        if (uLutKind[3] > 0) c = sampleLutAt(3, c);
        outColor = vec4(clamp(c, 0.0, 1.0), source.a);
      }`;
      function compile(type, text) {
        const shader = gl.createShader(type);
        gl.shaderSource(shader, text); gl.compileShader(shader);
        if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
          throw fail('GRADE_GL_FAILED', '调色 shader 编译失败：' + gl.getShaderInfoLog(shader));
        }
        return shader;
      }
      try {
        program = gl.createProgram();
        gl.attachShader(program, compile(gl.VERTEX_SHADER, vertex));
        gl.attachShader(program, compile(gl.FRAGMENT_SHADER, fragment));
        gl.linkProgram(program);
        if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
          throw fail('GRADE_GL_FAILED', '调色 program 链接失败');
        }
        gl.useProgram(program);
        const buffer = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
        const position = gl.getAttribLocation(program, 'aPos');
        gl.enableVertexAttribArray(position);
        gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0);
        for (const name of ['uSource', 'uExposure', 'uContrast', 'uSaturation', 'uTemp', 'uTint',
          'uVibrance', 'uHighlights', 'uShadows', 'uWhites', 'uBlacks', 'uGradeV2', 'uLinearExposure',
          'uGradeV3', 'uLift', 'uGamma', 'uGain', 'uCurvePts', 'uCurveCount',
          'uHslKnots', 'uHslA', 'uHslB', 'uHslC', 'uHslCount',
          'uLutKind', 'uLutStrength', 'uLutSize', 'uDomainMin', 'uDomainMax',
          'uLut3D0', 'uLut3D1', 'uLut3D2', 'uLut3D3',
          'uLut2D0', 'uLut2D1', 'uLut2D2', 'uLut2D3']) {
          let location = gl.getUniformLocation(program, name);
          if (location === null) location = gl.getUniformLocation(program, name + '[0]');
          uniforms[name] = location;
        }
        sourceTex = gl.createTexture();
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, sourceTex);
        for (const [key, value] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_MAG_FILTER, gl.LINEAR],
          [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]]) {
          gl.texParameteri(gl.TEXTURE_2D, key, value);
        }
        gl.uniform1i(uniforms.uSource, 0);
        for (let slot = 0; slot < 4; slot += 1) {
          gl.uniform1i(uniforms['uLut2D' + slot], 1 + slot);
          gl.uniform1i(uniforms['uLut3D' + slot], 5 + slot);
        }
        gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true);
        canvas.addEventListener('webglcontextlost', () => { disabled = true; gl = null; });
        return gl;
      } catch (error) {
        disabled = true; gl = null;
        throw error;
      }
    }

    function uploadLutSlot(lut, slot, key) {
      let state = lutSlotState[slot];
      if (!state) state = lutSlotState[slot] = { key: null, kind: '', tex2d: null, tex3d: null };
      const effectiveKey = key || '';
      if (effectiveKey && state.key === effectiveKey && state.kind === lut.kind) return;
      // Upload as RGB16F/FLOAT: 8-bit RGB clamped LUT outputs above 1.0 and made
      // the GPU diverge from the CPU float path. Values >1 must survive here.
      const data = lut.data instanceof Float32Array ? lut.data : new Float32Array(lut.data);
      for (let index = 0; index < 8 && gl.getError() !== gl.NO_ERROR; index += 1) {
        /* drain stale errors before upload; bounded in case the context is lost */
      }
      if (lut.kind === '3d') {
        if (!state.tex3d) state.tex3d = gl.createTexture();
        gl.activeTexture(gl.TEXTURE0 + 5 + slot);
        gl.bindTexture(gl.TEXTURE_3D, state.tex3d);
        gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_3D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        for (const axis of [gl.TEXTURE_WRAP_S, gl.TEXTURE_WRAP_T, gl.TEXTURE_WRAP_R]) {
          gl.texParameteri(gl.TEXTURE_3D, axis, gl.CLAMP_TO_EDGE);
        }
        gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
        gl.texImage3D(gl.TEXTURE_3D, 0, gl.RGB16F, lut.size, lut.size, lut.size, 0,
          gl.RGB, gl.FLOAT, data);
      } else {
        if (!state.tex2d) state.tex2d = gl.createTexture();
        gl.activeTexture(gl.TEXTURE0 + 1 + slot);
        gl.bindTexture(gl.TEXTURE_2D, state.tex2d);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB16F, lut.size, 1, 0, gl.RGB, gl.FLOAT, data);
      }
      const error = gl.getError();
      if (error !== gl.NO_ERROR) {
        throw fail('GRADE_GL_FAILED', 'LUT 纹理上传失败（WebGL error ' + error + '）');
      }
      state.key = effectiveKey;
      state.kind = lut.kind;
    }

    function applyGl(source, grade, lut, target, width, height, lutKeyText) {
      if (!initGl()) return false;
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;
      gl.viewport(0, 0, width, height);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, sourceTex);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, source);
      gl.uniform1f(uniforms.uExposure, grade.basic.exposure_ev);
      gl.uniform1f(uniforms.uContrast, grade.basic.contrast);
      gl.uniform1f(uniforms.uSaturation, grade.basic.saturation);
      gl.uniform1f(uniforms.uTemp, grade.basic.temperature_shift / 100);
      gl.uniform1f(uniforms.uTint, grade.basic.tint_shift / 100);
      const v2 = grade.version === 2 || grade.version === 3 || grade.version === 4;
      const v3 = grade.version === 3 || grade.version === 4;
      gl.uniform1f(uniforms.uGradeV2, v2 ? 1 : 0);
      gl.uniform1f(uniforms.uLinearExposure,
        v2 && grade.exposure_domain === 'linear' ? 1 : 0);
      gl.uniform1f(uniforms.uGradeV3, v3 ? 1 : 0);
      if (v3) {
        const lift = grade.wheels.lift, gamma = grade.wheels.gamma, gain = grade.wheels.gain;
        gl.uniform4f(uniforms.uLift, lift.r, lift.g, lift.b, lift.m);
        gl.uniform4f(uniforms.uGamma, gamma.r, gamma.g, gamma.b, gamma.m);
        gl.uniform4f(uniforms.uGain, gain.r, gain.g, gain.b, gain.m);
        const points = new Float32Array(64 * 4);
        const counts = new Int32Array(4);
        CURVE_NAMES.forEach((name, curveIndex) => {
          const curve = grade.curves[name];
          counts[curveIndex] = curve.length;
          for (let index = 0; index < curve.length; index += 1) {
            const slot = curveIndex * 64 + Math.floor(index / 2) * 4 + (index % 2) * 2;
            points[slot] = curve[index][0];
            points[slot + 1] = curve[index][1];
          }
        });
        gl.uniform4fv(uniforms.uCurvePts, points);
        gl.uniform1iv(uniforms.uCurveCount, counts);
        const fits = prepareHslCurves(grade.hsl);
        const knots = new Float32Array(HSL_CURVE_TOTAL);
        const coefA = new Float32Array(HSL_CURVE_TOTAL);
        const coefB = new Float32Array(HSL_CURVE_TOTAL);
        const coefC = new Float32Array(HSL_CURVE_TOTAL);
        const hslCounts = new Int32Array(HSL_CURVE_COUNT);
        HSL_CURVE_KEYS.forEach((key, curveIndex) => {
          const fit = fits[key];
          const base = curveIndex * HSL_CURVE_STRIDE;
          hslCounts[curveIndex] = fit.A.length;
          fit.knots.forEach((value, index) => { knots[base + index] = value; });
          fit.A.forEach((value, index) => { coefA[base + index] = value; });
          fit.B.forEach((value, index) => { coefB[base + index] = value; });
          fit.C.forEach((value, index) => { coefC[base + index] = value; });
        });
        gl.uniform1fv(uniforms.uHslKnots, knots);
        gl.uniform1fv(uniforms.uHslA, coefA);
        gl.uniform1fv(uniforms.uHslB, coefB);
        gl.uniform1fv(uniforms.uHslC, coefC);
        gl.uniform1iv(uniforms.uHslCount, hslCounts);
      }
      gl.uniform1f(uniforms.uVibrance, v2 ? grade.basic.vibrance : 0);
      gl.uniform1f(uniforms.uHighlights, v2 ? grade.basic.highlights : 0);
      gl.uniform1f(uniforms.uShadows, v2 ? grade.basic.shadows : 0);
      gl.uniform1f(uniforms.uWhites, v2 ? grade.basic.whites : 0);
      gl.uniform1f(uniforms.uBlacks, v2 ? grade.basic.blacks : 0);
      const chain = resolveEngineLuts(grade, lut);
      if (chain.length) {
        chain.forEach((item, slot) => {
          const identity = lutKeyText || item.lut.cacheKey || '';
          const slotKey = identity ? (identity + '|' + (item.lut.cacheKey || '') + '|' + slot) : '';
          uploadLutSlot(item.lut, slot, slotKey);
        });
        const kinds = new Int32Array(4);
        const strengths = new Float32Array(4);
        const sizes = new Float32Array(4);
        const domainMin = new Float32Array(12);
        const domainMax = new Float32Array(12);
        chain.forEach((item, slot) => {
          const entryLut = item.lut;
          kinds[slot] = entryLut.kind === '3d' ? 2 : 1;
          strengths[slot] = item.strength;
          sizes[slot] = entryLut.size;
          domainMin[slot * 3] = entryLut.domainMin[0];
          domainMin[slot * 3 + 1] = entryLut.domainMin[1];
          domainMin[slot * 3 + 2] = entryLut.domainMin[2];
          domainMax[slot * 3] = entryLut.domainMax[0];
          domainMax[slot * 3 + 1] = entryLut.domainMax[1];
          domainMax[slot * 3 + 2] = entryLut.domainMax[2];
        });
        gl.uniform1iv(uniforms.uLutKind, kinds);
        gl.uniform1fv(uniforms.uLutStrength, strengths);
        gl.uniform1fv(uniforms.uLutSize, sizes);
        gl.uniform3fv(uniforms.uDomainMin, domainMin);
        gl.uniform3fv(uniforms.uDomainMax, domainMax);
      } else {
        gl.uniform1iv(uniforms.uLutKind, new Int32Array(4));
        gl.uniform1fv(uniforms.uLutStrength, new Float32Array(4));
      }
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      const context = target.getContext('2d');
      if (!context) throw fail('GRADE_TARGET_FAILED', '无法创建调色目标 canvas');
      context.clearRect(0, 0, width, height);
      context.drawImage(canvas, 0, 0, width, height);
      return true;
    }

    function applyCpu(source, grade, lut, target, width, height) {
      if (!target.__filmGradeScratch) {
        target.__filmGradeScratch = document.createElement('canvas');
      }
      const scratch = target.__filmGradeScratch;
      if (scratch.width !== width) scratch.width = width;
      if (scratch.height !== height) scratch.height = height;
      const context = scratch.getContext('2d', {willReadFrequently: true});
      const targetContext = target.getContext('2d');
      if (!context || !targetContext) throw fail('GRADE_TARGET_FAILED', '无法创建调色 scratch canvas');
      context.clearRect(0, 0, width, height);
      context.drawImage(source, 0, 0, width, height);
      const image = context.getImageData(0, 0, width, height);
      const pixels = image.data;
      const chain = resolveEngineLuts(grade, lut);
      const neutral = isNeutral(grade);
      const v3 = grade.version === 3 || grade.version === 4;
      const hslFits = v3 && !neutral ? prepareHslCurves(grade.hsl) : null;
      for (let index = 0; index < pixels.length; index += 4) {
        if (neutral) continue;
        let [r, g, b] = applyBasic(pixels[index] / 255, pixels[index + 1] / 255, pixels[index + 2] / 255, grade.basic, grade);
        if (v3) {
          [r, g, b] = applyGradeV3(r, g, b, grade, hslFits);
        }
        for (const item of chain) {
          const mapped = item.lut.kind === '3d'
            ? sample3d(item.lut, r, g, b)
            : [sample1d(item.lut, r, 0), sample1d(item.lut, g, 1), sample1d(item.lut, b, 2)];
          r = lerp(r, mapped[0], item.strength);
          g = lerp(g, mapped[1], item.strength);
          b = lerp(b, mapped[2], item.strength);
        }
        pixels[index] = Math.max(0, Math.min(255, Math.round(r * 255)));
        pixels[index + 1] = Math.max(0, Math.min(255, Math.round(g * 255)));
        pixels[index + 2] = Math.max(0, Math.min(255, Math.round(b * 255)));
      }
      target.width = width; target.height = height;
      targetContext.putImageData(image, 0, 0);
    }

    return {
      apply(source, grade, lut, target, width, height, lutKeyText) {
        if (!source || !grade || !target || width < 1 || height < 1) {
          throw fail('GRADE_INVALID_ARGUMENT', '调色参数无效');
        }
        if (!isNeutral(grade)) {
          try {
            if (applyGl(source, grade, lut, target, width, height, lutKeyText || '')) return;
          } catch (error) {
            // Fall through to CPU only when WebGL itself is unavailable; a
            // shader/LUT upload error would silently produce different pixels.
            if (disabled) { /* CPU fallback */ } else { throw error; }
          }
        }
        applyCpu(source, grade, lut, target, width, height);
      },
      dispose() {
        if (gl) {
          try { gl.getExtension('WEBGL_lose_context').loseContext(); } catch (_) {}
        }
        gl = null; disabled = true;
      },
    };
  }

  window.FilmGrade = {
    parseGrade, parseCube, isNeutral, createEngine, applyBasic,
  };
})();

/* Multi-track browser preview from the authoritative film.html projection. */
(function(){
  'use strict';
  var state={data:null,time:0,playing:false,renderMode:false,inspectMode:false,originTime:0,originClock:0,lastParentUpdate:0,rev:'',seekId:0,tracks:[],duration:0,raf:0,currentRenderFrame:NaN,zoom:1,panX:0,panY:0};
  var stage=document.getElementById('stage'),viewport=document.getElementById('viewport'),notice=document.getElementById('notice');
  var byId=Object.create(null);
  function finite(v,fallback){var n=Number(v);return Number.isFinite(n)?n:fallback;}
  function clamp(v,min,max){return Math.max(min,Math.min(max,v));}
  function sourceBase(src){return String(src||'').split('#',1)[0];}
  function has(attrs,name){return !!attrs&&Object.prototype.hasOwnProperty.call(attrs,name);}
  function post(message){try{parent.postMessage(message,window.location.origin);}catch(_){}}
  var gradeEngine=(window.FilmGrade&&typeof window.FilmGrade.createEngine==='function')
    ?window.FilmGrade.createEngine():null;
  var gradeLutCache=Object.create(null);
  var GRADE_VISUAL_PROPERTIES=[
    'position','left','top','right','bottom','width','height','box-sizing',
    'margin-top','margin-right','margin-bottom','margin-left',
    'padding-top','padding-right','padding-bottom','padding-left',
    'border-top-width','border-right-width','border-bottom-width','border-left-width',
    'border-top-style','border-right-style','border-bottom-style','border-left-style',
    'border-top-color','border-right-color','border-bottom-color','border-left-color',
    'border-top-left-radius','border-top-right-radius','border-bottom-right-radius','border-bottom-left-radius',
    'object-fit','object-position','opacity','transform','transform-origin','transform-box',
    'rotate','translate','scale','filter','clip-path','clip-rule','z-index',
    'visibility','mix-blend-mode','isolation','will-change','contain',
    'overflow-x','overflow-y','box-shadow',
    'outline-width','outline-style','outline-color','outline-offset',
    'mask-image','mask-clip','mask-mode','mask-origin','mask-position','mask-repeat','mask-size','mask-composite',
    'backdrop-filter','perspective','perspective-origin','transform-style','backface-visibility'
  ];
  function gradeForClip(clip){
    var text=clip&&clip.attrs&&clip.attrs['data-film-grade'];
    if(!text||!window.FilmGrade)return null;
    try{return window.FilmGrade.parseGrade(text);}catch(error){return {error:error};}
  }
  function verifyGradeLut(buffer,sha){
    var check=sha?crypto.subtle.digest('SHA-256',buffer).then(function(digest){
      var hex=Array.prototype.map.call(new Uint8Array(digest),function(byte){
        return byte.toString(16).padStart(2,'0');
      }).join('');
      if(hex!==sha)throw new Error('LUT 哈希不匹配');
    }):Promise.resolve();
    return check.then(function(){
      return window.FilmGrade.parseCube(new TextDecoder('utf-8').decode(buffer));
    });
  }
  function loadOneGradeLut(spec,label){
    var url=String(spec&&spec.url||'');
    var sha=String(spec&&spec.sha||'');
    var inline=spec&&spec.inline;
    if(!url&&typeof inline!=='string'){
      return Promise.reject(new Error('LUT 资产缺失：'+label));
    }
    var key=sha||url||(spec&&spec.asset_id
      ?('inline:'+String(spec.asset_id)+':'+(typeof inline==='string'?inline.length:0))
      :'inline');
    if(gradeLutCache[key])return gradeLutCache[key];
    var source;
    if(typeof inline==='string'&&inline){
      // The offline renderer snapshots clip sources only; inline LUT bytes keep
      // preview, look and MP4 on exactly the same validated asset.
      source=verifyGradeLut(new TextEncoder().encode(inline),sha);
    }else{
      source=fetch(url).then(function(response){
        if(response.ok)return response;
        if(response.status===404){
          // Offline render serves project bytes from /media instead of the
          // Studio /api/editor/film/media route; retry against the page origin.
          var parsed=new URL(url,window.location.href);
          return fetch(window.location.origin+"/media"+(parsed.search||"")).then(function(fallback){
            if(!fallback.ok)throw new Error('LUT 读取失败：HTTP '+fallback.status);
            return fallback;
          });
        }
        throw new Error('LUT 读取失败：HTTP '+response.status);
      }).then(function(response){
        return response.arrayBuffer();
      }).then(function(buffer){
        return verifyGradeLut(buffer,sha);
      });
    }
    gradeLutCache[key]=source.then(function(lut){lut.cacheKey=key;return lut;}).catch(function(error){
      delete gradeLutCache[key];
      throw error;
    });
    return gradeLutCache[key];
  }
  function loadGradeLut(clip){
    return loadOneGradeLut({
      url:clip&&clip.grade_lut_url,
      sha:clip&&clip.grade_lut_sha256,
      inline:clip&&clip.grade_lut_data,
      asset_id:''
    },String(clip&&clip.id||''));
  }
  function loadGradeLuts(clip,grade){
    if(!grade)return Promise.resolve(null);
    if(grade.version!==4){
      return grade.lut?loadGradeLut(clip):Promise.resolve(null);
    }
    var entries=Array.isArray(grade.luts)?grade.luts:[];
    if(!entries.length)return Promise.resolve([]);
    var payloads=Array.isArray(clip&&clip.grade_luts)?clip.grade_luts:[];
    var chain=entries.map(function(entry,index){
      var item=payloads[index];
      var label=String(clip&&clip.id||'')+'#'+index;
      if(!item||typeof item!=='object'){
        return Promise.reject(new Error('LUT 资产缺失：'+label));
      }
      if(item.asset_id!==undefined&&String(item.asset_id)!==String(entry.asset_id)){
        return Promise.reject(new Error('LUT 资产不匹配：'+label));
      }
      return loadOneGradeLut({
        url:item.url,sha:item.sha256,inline:item.data,asset_id:entry.asset_id
      },label).catch(function(error){
        throw new Error('LUT 链加载失败（'+label+'）：'+String(error&&error.message||error));
      });
    });
    return Promise.all(chain);
  }
  function copyGradeStyles(source,target){
    var computed=window.getComputedStyle(source);
    target.style.cssText='';
    GRADE_VISUAL_PROPERTIES.forEach(function(name){
      var value=computed.getPropertyValue(name);
      if(value)target.style.setProperty(name,value);
    });
    target.style.setProperty('display','block','important');
    target.style.setProperty('pointer-events','none','important');
    target.style.setProperty('overflow','hidden');
  }
  function ensureGradeCanvas(entry){
    if(entry.renderCaptureCanvas)return entry.renderCaptureCanvas;
    var canvas=document.createElement('canvas');
    canvas.setAttribute('aria-hidden','true');
    canvas.setAttribute('data-grade-for',String(entry.clip&&entry.clip.id||''));
    entry.renderCaptureCanvas=canvas;
    entry.gradeCanvas=canvas;
    return canvas;
  }
  function hasGradeLut(entry){
    if(!entry||!entry.grade)return false;
    if(entry.grade.version===4)return !!(entry.grade.luts&&entry.grade.luts.length);
    return !!entry.grade.lut;
  }
  function gradeLutReady(entry){
    if(!hasGradeLut(entry))return true;
    if(entry.grade.version===4){
      return Array.isArray(entry.gradeLut)&&entry.gradeLut.length===entry.grade.luts.length;
    }
    return !!entry.gradeLut;
  }
  function gradeLutKey(entry){
    if(!entry||!entry.grade)return '';
    if(entry.grade.version===4){
      if(Array.isArray(entry.gradeLut)&&entry.gradeLut.length){
        return entry.gradeLut.map(function(lut){return String(lut&&lut.cacheKey||'');}).join('|');
      }
      var items=Array.isArray(entry.clip&&entry.clip.grade_luts)?entry.clip.grade_luts:[];
      return items.map(function(item,index){
        return String(item&&(item.sha256||item.url)||
          (entry.grade.luts&&entry.grade.luts[index]&&entry.grade.luts[index].asset_id)||'');
      }).join('|');
    }
    if(!entry.grade.lut)return '';
    // GPU textures are cached by this key; the asset id alone would reuse a stale
    // texture when the same asset id is re-imported with new bytes.
    return String(entry.clip&&entry.clip.grade_lut_sha256||'')||entry.grade.lut.asset_id;
  }
  function drawGraded(entry,source,frameNumber){
    if(!entry.grade)return false;
    if(entry.gradeError)throw entry.gradeError;
    if(!gradeEngine)throw new Error('Grade runtime 不可用');
    if(!gradeLutReady(entry))return false;
    var width=Number(source.videoWidth||source.naturalWidth||source.width||0);
    var height=Number(source.videoHeight||source.naturalHeight||source.height||0);
    if(!(width>0&&height>0))return false;
    var canvas=ensureGradeCanvas(entry);
    if(canvas.parentNode!==entry.el.parentNode||canvas.previousElementSibling!==entry.el){
      entry.el.parentNode.insertBefore(canvas,entry.el.nextSibling);
    }
    if(canvas.width!==width)canvas.width=width;
    if(canvas.height!==height)canvas.height=height;
    copyGradeStyles(entry.el,canvas);
    gradeEngine.apply(source,entry.grade,entry.gradeLut,canvas,width,height,
      gradeLutKey(entry));
    // The graded canvas is the single visual layer. Keep the source element
    // attached for decode/drawImage but stop it painting underneath, otherwise
    // semi-transparent samples composite twice (content-visibility is not part
    // of GRADE_VISUAL_PROPERTIES, so it is not copied onto the canvas).
    entry.el.style.setProperty('content-visibility','hidden','important');
    if(Number.isFinite(frameNumber))entry.gradeFrameNumber=frameNumber;
    return true;
  }
  var gradePreviewLast=0;
  function gradePreviewTick(now){
    if(!state.renderMode&&state.data&&now-gradePreviewLast>=33){
      gradePreviewLast=now;
      state.tracks.forEach(function(track){
        track.clips.forEach(function(entry){
          if(!entry.grade||entry.gradeError||!entry.active||entry.el.style.display==='none')return;
          try{
            if(entry.clip.tag==='video'&&entry.el.readyState>=2&&!entry.el.seeking){
              drawGraded(entry,entry.el,NaN);
            }else if(entry.clip.tag==='img'&&entry.el.complete&&entry.el.naturalWidth){
              drawGraded(entry,entry.el,NaN);
            }
          }catch(_){}
        });
      });
    }
    requestAnimationFrame(gradePreviewTick);
  }
  requestAnimationFrame(gradePreviewTick);
  function fitStage(){
    if(!state.data||!state.data.stage)return;
    var w=Math.max(1,finite(state.data.stage.width,1920)),h=Math.max(1,finite(state.data.stage.height,1080));
    var zoom=clamp(finite(state.zoom,1),0.5,4);
    var scale=Math.min(viewport.clientWidth/w,viewport.clientHeight/h)*zoom;
    var panX=finite(state.panX,0),panY=finite(state.panY,0);
    stage.style.width=w+'px';stage.style.height=h+'px';
    stage.style.transform='translate(-50%,-50%) translate('+panX+'px,'+panY+'px) scale('+scale+')';
  }
  function postViewState(){
    post({type:'film-runtime:view-state',zoom:finite(state.zoom,1),
      panX:finite(state.panX,0),panY:finite(state.panY,0)});
  }
  var panDrag=null;
  viewport.addEventListener('pointerdown',function(event){
    if(state.inspectMode||event.button!==0)return;
    panDrag={id:event.pointerId,x:event.clientX,y:event.clientY,
      panX:finite(state.panX,0),panY:finite(state.panY,0)};
    try{viewport.setPointerCapture(event.pointerId);}catch(_){}
    event.preventDefault();
  });
  viewport.addEventListener('pointermove',function(event){
    if(!panDrag||event.pointerId!==panDrag.id)return;
    state.panX=clamp(panDrag.panX+(event.clientX-panDrag.x),
      -2*viewport.clientWidth,2*viewport.clientWidth);
    state.panY=clamp(panDrag.panY+(event.clientY-panDrag.y),
      -2*viewport.clientHeight,2*viewport.clientHeight);
    fitStage();
  });
  function endPan(event){
    if(!panDrag||event.pointerId!==panDrag.id)return;
    panDrag=null;
    postViewState();
  }
  viewport.addEventListener('pointerup',endPan);
  viewport.addEventListener('pointercancel',endPan);
  function safeStyle(styleText,el){
    var allowed={left:1,top:1,width:1,height:1,opacity:1,'object-fit':1,'border-radius':1,rotate:1,'transform-origin':1,'clip-path':1,'z-index':1,'pointer-events':1};
    String(styleText||'').split(';').forEach(function(part){
      var colon=part.indexOf(':');if(colon<1)return;
      var key=part.slice(0,colon).trim().toLowerCase(),value=part.slice(colon+1).trim();
      if(!allowed[key]||!value||/[{};]/.test(value)||/url\s*\(|expression\s*\(|javascript:/i.test(value))return;
      if(['left','top','width','height'].indexOf(key)>=0&&!/^-?[0-9]+(?:\.[0-9]+)?px$/.test(value))return;
      if(key==='opacity'&&(!Number.isFinite(Number(value))||Number(value)<0||Number(value)>1))return;
      if(key==='object-fit'&&['cover','contain','fill','none','scale-down'].indexOf(value)<0)return;
      if(key==='transform-origin'&&!/^(0|50|100)%\s+(0|50|100)%$/.test(value))return;
      if(key==='pointer-events'&&value!=='none'&&value!=='auto')return;
      if(key==='z-index'&&(!/^-?\d{1,6}$/.test(value)||Math.abs(Number(value))>100000))return;
      if(key==='clip-path'){
        var inset=/^inset\(\s*-?(?:\d+(?:\.\d+)?|\.\d+)%(?:\s+-?(?:\d+(?:\.\d+)?|\.\d+)%){0,3}\s*\)$/;
        var ellipse=/^ellipse\(\s*\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%\s+at\s+\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%\s*\)$/;
        var polygon=/^polygon\(\s*\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%(?:\s*,\s*\d+(?:\.\d+)?%\s+\d+(?:\.\d+)?%){2,}\s*\)$/;
        if(!inset.test(value)&&!ellipse.test(value)&&!polygon.test(value))return;
      }
      el.style.setProperty(key,value);
    });
  }
  function parseClipFade(value){
    if(value==null||value==='')return {in:0,out:0};
    var parts=String(value).split(',');
    if(parts.length!==2)return {in:0,out:0};
    var fadeIn=Number(parts[0]),fadeOut=Number(parts[1]);
    if(!Number.isFinite(fadeIn)||!Number.isFinite(fadeOut)||fadeIn<0||fadeOut<0)return {in:0,out:0};
    return {in:fadeIn,out:fadeOut};
  }
  function clipFadeAt(entry,t){
    var fade=entry.fade||{in:0,out:0},clip=entry.clip;
    var local=Math.max(0,t-finite(clip.at,0)),factor=1;
    if(fade.in>0)factor=Math.min(factor,clamp(local/fade.in,0,1));
    if(fade.out>0&&clip.end!=null)factor=Math.min(factor,clamp((clip.end-t)/fade.out,0,1));
    return factor;
  }
  function mediaTime(clip,t){
    var at=finite(clip.at,0),speed=(clip.tag==='video'||clip.tag==='audio')?clamp(finite(clip.attrs&&clip.attrs.speed,1),0.25,4):1;
    return Math.max(0,finite(clip.src_in,0)+Math.max(0,t-at)*speed);
  }
  function validVolumeEasing(easing){
    if(easing==null||easing==='linear'||easing==='ease_in'||easing==='ease_out'||easing==='ease_in_out')return true;
    if(!easing||typeof easing!=='object'||Array.isArray(easing))return false;
    if(Object.keys(easing).sort().join(',')!=='end,preset,start,type'||easing.type!=='window')return false;
    return ['linear','ease_in','ease_out','ease_in_out'].includes(easing.preset)
      &&Number.isFinite(Number(easing.start))&&Number.isFinite(Number(easing.end))
      &&Number(easing.start)>=0&&Number(easing.start)<Number(easing.end)&&Number(easing.end)<=1;
  }
  function parseVolumeEnvelope(value){
    if(!value)return [];
    try{
      var points=typeof value==='string'?JSON.parse(value):value;
      if(!Array.isArray(points)||points.length<2||points.length>128)return [];
      var last=-1;
      for(var i=0;i<points.length;i++){
        if(!points[i]||!Number.isFinite(Number(points[i].t))||!Number.isFinite(Number(points[i].v))
            ||Number(points[i].t)<0||Number(points[i].t)>600||Number(points[i].v)<0||Number(points[i].v)>1
            ||Number(points[i].t)<=last||Object.keys(points[i]).some(function(key){return !['t','v','easing'].includes(key);})
            ||!validVolumeEasing(points[i].easing))return [];
        last=Number(points[i].t);
      }
      return points.map(function(point){
        var parsed={t:Number(point.t),v:Number(point.v)};
        if(point.easing&&point.easing!=='linear')parsed.easing=point.easing;
        return parsed;
      });
    }catch(_){return [];}
  }
  function volumeEaseAt(ratio,easing){
    var x=clamp(ratio,0,1);
    if(easing&&typeof easing==='object'&&!Array.isArray(easing)&&easing.type==='window'){
      var preset=String(easing.preset||'linear');
      var start=clamp(finite(easing.start,0),0,1),end=clamp(finite(easing.end,1),0,1);
      if(!(start<end))return x;
      var from=filmEase(start,preset),to=filmEase(end,preset);
      var span=to-from;
      if(Math.abs(span)<1e-12)return x;
      return clamp((filmEase(start+x*(end-start),preset)-from)/span,0,1);
    }
    return filmEase(x,easing||'linear');
  }
  function volumeEnvelopeAt(points,localTime){
    if(!points||!points.length)return 1;
    if(localTime<=points[0].t)return points[0].v;
    for(var i=0;i<points.length-1;i++){
      var left=points[i],right=points[i+1];
      if(localTime<=right.t){
        var ratio=(localTime-left.t)/(right.t-left.t);
        var amount=volumeEaseAt(ratio,right.easing||'linear');
        return left.v+(right.v-left.v)*amount;
      }
    }
    return points[points.length-1].v;
  }
  function makeClip(track,clip){
    var el,iframeLoaded=false,iframeLoadError=false,entry=null;
    if(clip.tag==='video')el=document.createElement('video');
    else if(clip.tag==='audio')el=document.createElement('audio');
    else if(clip.tag==='img')el=document.createElement('img');
    else if(clip.tag==='iframe')el=document.createElement('iframe');
    else if(clip.tag==='unmatched')el=document.createElement('div');
    else if(clip.tag==='gap')el=document.createElement('div');
    else return null;
    if(clip.tag==='iframe'){
      el.addEventListener('load',function(){
        iframeLoaded=true;if(entry)entry.iframeLoaded=true;
        // Only enable pointer hit-testing for HTML scenes while Inspect mode is on.
        // The normal preview deliberately uses pointer-events:none to keep the
        // monitor from stealing timeline/editor gestures.
        el.style.pointerEvents=state.inspectMode?'auto':'none';
        el.style.cursor=state.inspectMode?'crosshair':'';
        // Replay the current mode on load so a one-time postMessage cannot be lost.
        if(state.inspectMode&&el.contentWindow){
          try{el.contentWindow.postMessage({type:'film-inspect',enabled:true},'*');}catch(_){}
        }
      });
      el.addEventListener('error',function(){iframeLoadError=true;if(entry)entry.iframeLoadError=true;});
    }
    el.className='fs-runtime-media';el.id=String(clip.id||'');el.setAttribute('data-clip-id',clip.id);
    var clipClasses=String(clip.attrs&&clip.attrs.class||'').split(/\s+/).filter(function(name){return /^[A-Za-z_][A-Za-z0-9_-]{0,79}$/.test(name);});
    if(clipClasses.length)el.classList.add.apply(el.classList,clipClasses);
    if(clip.tag==='video'||clip.tag==='audio'){
      el.preload='auto';el.playsInline=true;
      el.volume=clamp(finite(clip.attrs&&clip.attrs.volume,1),0,1);
      el.muted=has(clip.attrs,'muted')||has(track.attrs,'muted')||has(track.attrs,'hidden');
      el.playbackRate=clamp(finite(clip.attrs&&clip.attrs.speed,1),0.25,4);
    }else if(clip.tag==='img'){
      el.alt=String(clip.attrs&&clip.attrs.alt||'');el.draggable=false;el.style.objectFit='contain';
    }else if(clip.tag==='iframe'){
      el.setAttribute('title',String(clip.attrs&&clip.attrs.title||'影片页面'));
      el.setAttribute('sandbox','allow-scripts');
      el.style.border='0';
    }else if(clip.tag==='gap'){
      el.classList.add('fs-runtime-gap');
      el.setAttribute('role','img');
      el.setAttribute('aria-label','有意留白（黑场）');
      el.style.backgroundColor='rgb(0,0,0)';
      el.style.border='0';
      el.style.pointerEvents='none';
    }else if(clip.tag==='unmatched'){
      var unmatchedAttrs=clip.attrs||{};
      var requirement=String(unmatchedAttrs['data-unmatched-requirement']||'\u9700\u6c42\u6587\u672c\u7f3a\u5931');
      var reason=String(unmatchedAttrs['data-unmatched-reason']||'UNSPECIFIED');
      el.classList.add('fs-runtime-unmatched');
      el.setAttribute('role','img');
      el.setAttribute('aria-label','\u672a\u5339\u914d\u7d20\u6750\uff1a'+requirement);
      el.setAttribute('data-unmatched-reason',reason.slice(0,200));
      var status=document.createElement('span');
      status.className='fs-runtime-unmatched-status';
      status.textContent='\u672a\u5339\u914d\u7d20\u6750 \u00b7 \u5f85\u8865\u955c\u5934';
      var text=document.createElement('strong');
      text.className='fs-runtime-unmatched-requirement';
      text.textContent=requirement;
      var detail=document.createElement('small');
      detail.className='fs-runtime-unmatched-reason';
      detail.textContent='\u539f\u56e0\uff1a'+reason;
      el.appendChild(status);el.appendChild(text);el.appendChild(detail);
    }
    // An unresolved slot is a visible diagnostic, not user-styled media. Do not let legacy clip styles hide or move its slate.
    if(clip.tag!=='unmatched'&&clip.tag!=='gap')safeStyle(clip.attrs&&clip.attrs.style,el);
    var compositionMask=String(clip.attrs&&clip.attrs['data-film-mask-space']||'')==='composition'
      &&(clip.tag==='video'||clip.tag==='img');
    var maskHost=null;
    if(compositionMask){
      // Keep composition-space clipping independent from the media clip's
      // Transform/keyframes by clipping a stage-sized wrapper around the child.
      maskHost=document.createElement('div');
      maskHost.className='fs-runtime-mask-host';
      maskHost.setAttribute('data-film-mask-host',String(clip.id||''));
      maskHost.style.position='absolute';
      maskHost.style.left='0px';maskHost.style.top='0px';
      maskHost.style.width=state.data.stage.width+'px';
      maskHost.style.height=state.data.stage.height+'px';
      maskHost.style.overflow='hidden';maskHost.style.pointerEvents='none';
      maskHost.style.clipPath=String(el.style.clipPath||'');
      el.style.clipPath='';
    }
    if(clip.tag==='video'||clip.tag==='img'){
      if(!String(clip.attrs&&clip.attrs.style||'').match(/(?:^|;)\s*object-fit\s*:/i))el.style.objectFit='contain';
    }
    var x=finite(clip.attrs&&clip.attrs.x,NaN),y=finite(clip.attrs&&clip.attrs.y,NaN);
    var w=finite(clip.attrs&&clip.attrs.width,NaN),h=finite(clip.attrs&&clip.attrs.height,NaN);
    if(Number.isFinite(x))el.style.left=clamp(x,0,1)*state.data.stage.width+'px';
    if(Number.isFinite(y))el.style.top=clamp(y,0,1)*state.data.stage.height+'px';
    if(Number.isFinite(w))el.style.width=clamp(w,0.001,1)*state.data.stage.width+'px';
    if(Number.isFinite(h))el.style.height=clamp(h,0.001,1)*state.data.stage.height+'px';
    if(!el.style.left)el.style.left='0px';
    if(!el.style.top)el.style.top='0px';
    if(!el.style.width)el.style.width=state.data.stage.width+'px';
    if(!el.style.height)el.style.height=state.data.stage.height+'px';
    var rotate=finite(clip.attrs&&clip.attrs.rotate,NaN),opacity=finite(clip.attrs&&clip.attrs.opacity,NaN);
    if(Number.isFinite(rotate))el.style.rotate=rotate+'deg';
    if(Number.isFinite(opacity))el.style.opacity=String(clamp(opacity,0,1));
    var src=sourceBase(clip.media_url||'');
    var filmTransform=null,filmKeyframes=[];
    try{filmTransform=JSON.parse(String(clip.attrs&&clip.attrs['data-film-transform']||'null'));}catch(_){}
    try{filmKeyframes=JSON.parse(String(clip.attrs&&clip.attrs['data-film-keyframes']||'[]'));}catch(_){}
    if(!Array.isArray(filmKeyframes))filmKeyframes=[];
    var baseClipPath=String(maskHost?maskHost.style.clipPath:(el.style.clipPath||''));
    var maskKeyframes=parseMaskKeyframes(clip.attrs&&clip.attrs['data-film-mask-keyframes']);
    entry={track:track,clip:clip,el:el,active:false,iframeLoaded:iframeLoaded,iframeLoadError:iframeLoadError,
      volumeEnvelope:parseVolumeEnvelope(clip.attrs&&clip.attrs.volume_envelope),
      filmTransform:filmTransform&&typeof filmTransform==='object'?filmTransform:null,
      filmKeyframes:filmKeyframes,maskKeyframes:maskKeyframes,baseClipPath:baseClipPath,
      maskHost:maskHost,hostElement:maskHost,
      fade:parseClipFade(clip.attrs&&clip.attrs.fade),baseOpacity:clamp(finite(clip.attrs&&clip.attrs.opacity,finite(el.style.opacity||1,1)),0,1),
      renderCaptureCanvas:null,
      grade:null,gradeLut:null,gradeLutPromise:null,gradeError:null,gradeCanvas:null,gradeFrameNumber:null,
      lastPresentedFrames:NaN,lastPresentedMediaTime:NaN,renderCaptureFrameNumber:null,initialFrameCallbackId:null,initialFramePromise:null,initialFrameResolve:null};
    byId[clip.id]=entry;
    var grade=gradeForClip(clip);
    if(grade&&grade.error){
      entry.gradeError=grade.error;
    }else if(grade&&(clip.tag==='video'||clip.tag==='img')){
      entry.grade=grade;
      entry.gradeLutPromise=loadGradeLuts(clip,grade).then(function(luts){
        entry.gradeLut=luts;return luts;
      }).catch(function(error){entry.gradeError=error;return null;});
    }
    // Register before assigning src; this captures the first frame even when it
    // arrives before prepareFrameEntry begins its exact-time seek.
    if(clip.tag==='video')startInitialVideoFrameWait(entry);
    if(src&&clip.tag!=='unmatched'&&clip.tag!=='gap')el.src=src;
    return entry;
  }
  function pauseAll(){
    state.tracks.forEach(function(track){
      track.clips.forEach(function(entry){
        if(entry.el.tagName==='VIDEO'||entry.el.tagName==='AUDIO'){try{entry.el.pause();}catch(_){}}
      });
    });
  }
  function loadDocument(data,rev){
    if(!data||!data.exists||!Array.isArray(data.tracks)){
      pauseAll();state.data=null;stage.innerHTML='';notice.style.display='grid';notice.textContent='等待 Studio 影片文档';return;
    }
    var time=state.time,playing=state.playing;
    pauseAll();stage.innerHTML='';byId=Object.create(null);
    var nextRev=rev||data.rev||'';
    if(state.rev!==nextRev){state.zoom=1;state.panX=0;state.panY=0;}
    state.data=data;state.rev=nextRev;state.duration=Math.max(0,finite(data.duration,0));state.tracks=[];
    var oldStyle=document.getElementById('film-document-style');
    if(oldStyle)oldStyle.remove();
    if(data.render_css){
      var filmStyle=document.createElement('style');filmStyle.id='film-document-style';filmStyle.textContent=String(data.render_css);document.head.appendChild(filmStyle);
    }
    var tracks=data.tracks;
    tracks.forEach(function(track,index){
      var lane=document.createElement('div');lane.className='fs-runtime-track';lane.id=String(track.id||'');lane.setAttribute('data-track-id',track.id);
      var trackClasses=String(track.attrs&&track.attrs.class||'').split(/\s+/).filter(function(name){return /^[A-Za-z_][A-Za-z0-9_-]{0,79}$/.test(name);});
      if(trackClasses.length)lane.classList.add.apply(lane.classList,trackClasses);
      var requestedTrackZ=finite(track.attrs&&track.attrs["data-render-z-index"],NaN);
      // Last unnumbered timeline track is the foreground. Explicit migrated
      // data-render-z-index always overrides this fallback.
      lane.style.zIndex=Number.isFinite(requestedTrackZ)&&Math.floor(requestedTrackZ)===requestedTrackZ
        ?String(clamp(requestedTrackZ,-1000000,1000000)):String(index);
      if(has(track.attrs,'hidden'))lane.style.display='none';
      var entries=[];
      (track.clips||[]).forEach(function(clip){
        var entry=makeClip(track,clip);
        if(entry){
          if(entry.hostElement){entry.hostElement.appendChild(entry.el);lane.appendChild(entry.hostElement);}
          else lane.appendChild(entry.el);
          entries.push(entry);
        }
      });
      stage.appendChild(lane);
      // Capture class-based opacity after attachment so a fade multiplies, rather
      // than overwrites, any opacity supplied by the document's authored CSS.
      entries.forEach(function(entry){
        var attrs=entry.clip.attrs||{},styleText=String(attrs.style||'');
        if(!has(attrs,'opacity')&&!/(?:^|;)\s*opacity\s*:/i.test(styleText)){
          entry.baseOpacity=clamp(finite(window.getComputedStyle(entry.el).opacity,1),0,1);
        }
      });
      state.tracks.push({data:track,el:lane,clips:entries});
    });
    notice.style.display=state.tracks.length?'none':'grid';
    if(!state.tracks.length)notice.textContent='当前影片没有可显示的轨道';
    fitStage();state.time=clamp(time,0,state.duration);renderTime(state.time,true);
    state.playing=playing;
    if(playing){state.originTime=state.time;state.originClock=performance.now();}
    post({type:'film-runtime:loaded',rev:state.rev});
  }
  function parseMaskKeyframes(value){
    if(!value)return [];
    try{
      var points=typeof value==='string'?JSON.parse(value):value;
      if(!Array.isArray(points)||points.length<1||points.length>128)return [];
      var normalized=[],vertexCount=-1,last=-1;
      for(var i=0;i<points.length;i++){
        var point=points[i],at=Number(point&&point.at),easing=String(point&&point.easing||'linear'),
            value=point&&point.value;
        if(!Number.isFinite(at)||at<0||at>600||at<=last||!Array.isArray(value)||value.length<3||value.length>64)return [];
        if(vertexCount<0)vertexCount=value.length;
        if(value.length!==vertexCount)return [];
        var vertices=[];
        for(var v=0;v<value.length;v++){
          var pair=value[v];
          if(!Array.isArray(pair)||pair.length!==2)return [];
          var x=Number(pair[0]),y=Number(pair[1]);
          if(!Number.isFinite(x)||!Number.isFinite(y)||x<0||x>1||y<0||y>1)return [];
          vertices.push([x,y]);
        }
        if(['linear','ease_in','ease_out','ease_in_out'].indexOf(easing)<0)easing='linear';
        normalized.push({at:at,value:vertices,easing:easing});
        last=at;
      }
      return normalized;
    }catch(_){return [];}
  }
  function polygonFromVertices(vertices){
    return 'polygon('+vertices.map(function(pair){
      return (Number(pair[0])*100).toFixed(6).replace(/0+$/,'').replace(/\.$/,'')+'% '+
        (Number(pair[1])*100).toFixed(6).replace(/0+$/,'').replace(/\.$/,'')+'%';
    }).join(', ')+')';
  }
  function applyFilmMaskKeyframes(entry,t){
    var points=entry.maskKeyframes||[],target=entry.maskHost||entry.el;
    if(!points.length){target.style.clipPath=entry.baseClipPath;return;}
    var local=Math.max(0,t-finite(entry.clip.at,0));
    if(local<points[0].at){target.style.clipPath=entry.baseClipPath;return;}
    var left=points[0],right=null;
    for(var i=1;i<points.length;i++){
      if(local<=points[i].at){left=points[i-1];right=points[i];break;}
      left=points[i];
    }
    var vertices=left.value;
    if(right){
      var span=right.at-left.at;
      var ratio=span<=0?1:filmEase((local-left.at)/span,right.easing);
      vertices=left.value.map(function(pair,index){
        return [
          pair[0]+(right.value[index][0]-pair[0])*ratio,
          pair[1]+(right.value[index][1]-pair[1])*ratio
        ];
      });
    }
    target.style.clipPath=polygonFromVertices(vertices);
  }
  function filmBezierEase(progress,curve){
    var x=clamp(progress,0,1),x1=clamp(finite(curve&&curve.x1,0.25),0,1),
        y1=clamp(finite(curve&&curve.y1,0.1),0,1),
        x2=clamp(finite(curve&&curve.x2,0.25),0,1),
        y2=clamp(finite(curve&&curve.y2,1),0,1);
    function cubic(t,a,b){
      var inverse=1-t;
      return 3*inverse*inverse*t*a+3*inverse*t*t*b+t*t*t;
    }
    if(x<=0||x>=1)return x;
    var low=0,high=1;
    for(var i=0;i<28;i++){
      var middle=(low+high)*0.5;
      if(cubic(middle,x1,x2)<x)low=middle;else high=middle;
    }
    return clamp(cubic((low+high)*0.5,y1,y2),0,1);
  }
  function filmEase(value,mode){
    var x=clamp(value,0,1);
    if(typeof mode==='string'){
      if(mode==='ease_in')return x*x;
      if(mode==='ease_out')return 1-(1-x)*(1-x);
      if(mode==='ease_in_out')return x<0.5?2*x*x:1-Math.pow(-2*x+2,2)/2;
      return x;
    }
    if(!mode||typeof mode!=='object')return x;
    var type=String(mode.type||'linear');
    if(type==='bezier'){
      return filmBezierEase(x,mode);
    }
    if(type==='window'){
      var base=mode.curve&&mode.curve.type==='bezier'?mode.curve:String(mode.preset||'linear');
      var windowStart=clamp(finite(mode.start,0),0,1),windowEnd=clamp(finite(mode.end,1),0,1);
      if(windowEnd<=windowStart)return x;
      var low=filmEase(windowStart,base),high=filmEase(windowEnd,base);
      if(Math.abs(high-low)<1e-12)return x;
      return clamp((filmEase(windowStart+(windowEnd-windowStart)*x,base)-low)/(high-low),0,1);
    }
    var direction=String(mode.mode||'in').toLowerCase().replace(/_/g,'');
    var params=mode.parameters||{};
    function easeIn(t){
      if(type==='quad')return t*t;
      if(type==='cubic')return t*t*t;
      if(type==='quart')return t*t*t*t;
      if(type==='quint')return t*t*t*t*t;
      if(type==='sine')return 1-Math.cos(t*Math.PI/2);
      if(type==='expo')return t===0?0:Math.pow(2,10*t-10);
      if(type==='circ')return 1-Math.sqrt(Math.max(0,1-t*t));
      if(type==='back'){
        var overshoot=Number.isFinite(Number(params.overshoot))?Number(params.overshoot):1.70158;
        return (overshoot+1)*t*t*t-overshoot*t*t;
      }
      if(type==='elastic'){
        if(t===0||t===1)return t;
        var amplitude=Number.isFinite(Number(params.amplitude))?Math.max(1,Number(params.amplitude)):1;
        var period=Number.isFinite(Number(params.period))?Math.max(0.01,Number(params.period)):0.3;
        var shift=period/(2*Math.PI)*Math.asin(1/amplitude);
        return -amplitude*Math.pow(2,10*t-10)*Math.sin((t*10-10-shift*10)*2*Math.PI/period);
      }
      return t;
    }
    if(type==='linear')return x;
    if(direction==='out')return 1-easeIn(1-x);
    if(direction==='inout')return x<0.5?easeIn(x*2)/2:1-easeIn((1-x)*2)/2;
    return easeIn(x);
  }
  function filmKeyframeValue(channels,property,time,fallback){
    var channel=(channels||[]).find(function(item){return item&&item.property===property;});
    var points=channel&&Array.isArray(channel.keyframes)?channel.keyframes:[];
    if(!points.length)return fallback;
    if(time<finite(points[0].at,0))return fallback;
    if(time===finite(points[0].at,0))return finite(points[0].value,fallback);
    for(var i=1;i<points.length;i++){
      var right=points[i],left=points[i-1],rightAt=finite(right.at,0),leftAt=finite(left.at,0);
      if(time<=rightAt){
        var span=rightAt-leftAt;
        if(span<=0)return finite(right.value,fallback);
        var ratio=filmEase((time-leftAt)/span,right.easing);
        return finite(left.value,fallback)+(finite(right.value,fallback)-finite(left.value,fallback))*ratio;
      }
    }
    return finite(points[points.length-1].value,fallback);
  }
  function inferFilmTransformFromLayout(entry){
    var el=entry.el,stage=state.data&&state.data.stage||{};
    var stageW=Math.max(1,finite(stage.width,1920)),stageH=Math.max(1,finite(stage.height,1080));
    var style=el.style||{},width=Math.max(1,finite(el.offsetWidth,parseFloat(style.width)||1));
    var height=Math.max(1,finite(el.offsetHeight,parseFloat(style.height)||1));
    var left=finite(el.offsetLeft,parseFloat(style.left)||0),top=finite(el.offsetTop,parseFloat(style.top)||0);
    var rotationText=String(style.rotate||"");
    if(!rotationText||rotationText==="none"){
      try{rotationText=String(window.getComputedStyle(el).rotate||"");}catch(_){}
    }
    var rotationMatch=rotationText.match(/-?\\d+(?:\\.\\d+)?/);
    var rotation=rotationMatch?Number(rotationMatch[0]):0;
    return {
      x:clamp((left+width*0.5)/stageW,0,1),
      y:clamp((top+height*0.5)/stageH,0,1),
      scale:1,scale_x:1,scale_y:1,rotation:rotation,
      opacity:entry.baseOpacity,anchor:"center",stage_width:stageW,stage_height:stageH,
      base_width:width,base_height:height
    };
  }
  function applyFilmTransform(entry,t){
    var cfg=entry.filmTransform;
    var channels=entry.filmKeyframes||[],local=Math.max(0,t-finite(entry.clip.at,0));
    if(!cfg&&channels.length){
      var hasPose=channels.some(function(channel){
        return channel&&["x","y","scale","scale_x","scale_y","camera_x","camera_y","camera_scale"].indexOf(channel.property)>=0;
      });
      if(hasPose){
        cfg=inferFilmTransformFromLayout(entry);
        entry.filmTransform=cfg;
      }else{
        // Non-positional animation must work for ordinary authored scene clips too.
        // Keep the existing box geometry and animate only the requested CSS properties.
        if(channels.some(function(channel){return channel&&channel.property==="rotation";})){
          var rotationText=String(entry.el.style.rotate||"");
          var rotationMatch=rotationText.match(/-?\\d+(?:\\.\\d+)?/);
          var rotationBase=rotationMatch?Number(rotationMatch[0]):0;
          entry.el.style.rotate=clamp(filmKeyframeValue(channels,"rotation",local,rotationBase),-3600,3600)+"deg";
        }
        if(channels.some(function(channel){return channel&&channel.property==="offset_x"||channel&&channel.property==="offset_y";})){
          var offsetX=clamp(filmKeyframeValue(channels,"offset_x",local,0),-10000,10000);
          var offsetY=clamp(filmKeyframeValue(channels,"offset_y",local,0),-10000,10000);
          entry.el.style.translate=offsetX+"px "+offsetY+"px";
        }
        if(channels.some(function(channel){return channel&&channel.property==="blur";})){
          var blur=clamp(filmKeyframeValue(channels,"blur",local,0),0,100);
          entry.el.style.filter=blur>0?"blur("+blur+"px)":"none";
        }
        return clamp(filmKeyframeValue(channels,"opacity",local,entry.baseOpacity),0,1);
      }
    }
    if(!cfg)return entry.baseOpacity;
    var x=clamp(filmKeyframeValue(channels,'x',local,finite(cfg.x,0.5)),0,1);
    var y=clamp(filmKeyframeValue(channels,'y',local,finite(cfg.y,0.5)),0,1);
    var scale=clamp(filmKeyframeValue(channels,'scale',local,finite(cfg.scale,1)),0.1,5);
    // Camera-space channels are deterministic 2D view transforms. Keep a default
    // camera centered at (0.5, 0.5) with unit scale; movement shifts clips in the
    // opposite direction to camera travel, while zoom scales around frame center.
    var cameraX=clamp(filmKeyframeValue(channels,'camera_x',local,0.5),0,1);
    var cameraY=clamp(filmKeyframeValue(channels,'camera_y',local,0.5),0,1);
    var cameraScale=clamp(filmKeyframeValue(channels,'camera_scale',local,1),0.1,5);
    if(cameraX!==0.5||cameraY!==0.5||cameraScale!==1){
      x=clamp(0.5+(x-cameraX)*cameraScale,0,1);
      y=clamp(0.5+(y-cameraY)*cameraScale,0,1);
      scale=clamp(scale*cameraScale,0.1,5);
    }
    var rotation=clamp(filmKeyframeValue(channels,'rotation',local,finite(cfg.rotation,0)),-3600,3600);
    var opacity=clamp(filmKeyframeValue(channels,'opacity',local,finite(cfg.opacity,1)),0,1);
    var blur=clamp(filmKeyframeValue(channels,'blur',local,0),0,100);
    var offsetX=clamp(filmKeyframeValue(channels,'offset_x',local,0),-10000,10000);
    var offsetY=clamp(filmKeyframeValue(channels,'offset_y',local,0),-10000,10000);
    var stageW=Math.max(1,finite(cfg.stage_width,state.data.stage.width));
    var stageH=Math.max(1,finite(cfg.stage_height,state.data.stage.height));
    var baseW=Math.max(1,finite(cfg.base_width,stageW));
    var baseH=Math.max(1,finite(cfg.base_height,stageH));
    var anchors={
      top_left:[0,0],top_center:[0.5,0],top_right:[1,0],
      center_left:[0,0.5],center:[0.5,0.5],center_right:[1,0.5],
      bottom_left:[0,1],bottom_center:[0.5,1],bottom_right:[1,1]
    };
    var anchor=anchors[cfg.anchor]||anchors.center;
    var scaleX=clamp(filmKeyframeValue(channels,'scale_x',local,finite(cfg.scale_x,1)),0.1,5);
    var scaleY=clamp(filmKeyframeValue(channels,'scale_y',local,finite(cfg.scale_y,1)),0.1,5);
    var width=baseW*scale*scaleX,height=baseH*scale*scaleY;
    entry.el.style.left=(x*stageW-anchor[0]*width)+'px';
    entry.el.style.top=(y*stageH-anchor[1]*height)+'px';
    entry.el.style.width=width+'px';entry.el.style.height=height+'px';
    entry.el.style.transformOrigin=(anchor[0]*100)+'% '+(anchor[1]*100)+'%';
    entry.el.style.rotate=rotation+'deg';
    entry.el.style.translate=offsetX+'px '+offsetY+'px';
    entry.el.style.filter=blur>0?'blur('+blur+'px)':'none';
    return opacity;
  }
  function syncMedia(entry,t,active,forceSeek){
    var clip=entry.clip,track=entry.track,el=entry.el,tag=clip.tag,attrs=clip.attrs||{};
    var muted=has(track.attrs,'hidden')||has(track.attrs,'muted')||has(attrs,'muted');
    if(!active||has(track.attrs,'hidden')){
      el.style.display='none';entry.active=false;
      if(entry.renderCaptureCanvas)entry.renderCaptureCanvas.style.display='none';
      if(tag==='video'||tag==='audio'){try{el.pause();}catch(_){}}
      return;
    }
    el.style.display=tag==='unmatched'?'flex':'block';
    var fadeFactor=clipFadeAt(entry,t);
    var transformOpacity=applyFilmTransform(entry,t);
    applyFilmMaskKeyframes(entry,t);
    if(tag!=='audio')el.style.opacity=String(clamp(transformOpacity*fadeFactor,0,1));
    if(tag==='iframe'){
      var localTime=mediaTime(clip,t);
      // During offline frame capture, prepareFrameEntry sends the strict frame(t)
      // request and waits for its acknowledgement; avoid a duplicate legacy seek.
      if(!state.renderMode){
        try{
          if(el.contentWindow)el.contentWindow.postMessage({
            type:'film-time',time:localTime,overrides:attrs.overrides||null
          },'*');
        }catch(_){}
      }
      entry.active=true;return;
    }
    if(tag==='img'||tag==='unmatched'||tag==='gap'){entry.active=true;return;}
    var desired=mediaTime(clip,t),speed=clamp(finite(attrs.speed,1),0.25,4);
    el.playbackRate=speed;
    var baseVolume=clamp(finite(attrs.volume,1),0,1);
    var localTime=Math.max(0,t-finite(clip.at,0));
    el.volume=clamp(baseVolume*volumeEnvelopeAt(entry.volumeEnvelope,localTime)*fadeFactor,0,1);
    el.muted=state.renderMode||muted;
    var drift=Math.abs(finite(el.currentTime,0)-desired);
    // In deterministic offline capture, prepareFrameEntry owns source-time seeking
    // and presentation verification. Seeking here makes currentTime look correct
    // before the decoder has actually presented the requested frame.
    if(!state.renderMode&&(forceSeek||!entry.active||drift>(state.playing?0.45:0.04))){
      try{el.currentTime=desired;}catch(_){}
    }
    if(state.playing&&!state.renderMode){
      if(el.paused){var promise=el.play();if(promise&&promise.catch)promise.catch(function(){});}
      else if(drift>0.8){try{el.currentTime=desired;}catch(_){}}
    }else{try{el.pause();}catch(_){}}
    entry.active=true;
  }
  function renderTime(value,forceSeek){
    if(!state.data)return;
    state.time=clamp(finite(value,0),0,state.duration);
    state.tracks.forEach(function(track){
      track.clips.forEach(function(entry){
        var clip=entry.clip,at=finite(clip.at,0),end=clip.end;
        var isIntentionalGap=entry.clip.tag==='gap';
        var active=at<=state.time&&(end==null||state.time<end||(!isIntentionalGap&&!state.renderMode&&Math.abs(state.time-end)<0.0001));
        syncMedia(entry,state.time,active,!!forceSeek);
      });
    });
    var now=performance.now();
    if(now-state.lastParentUpdate>90){state.lastParentUpdate=now;post({type:'film-runtime:time',time:state.time,playing:state.playing,duration:state.duration,rev:state.rev,seekId:state.seekId});}
  }
  function frame(){
    if(!state.playing)return;
    var t=state.originTime+(performance.now()-state.originClock)/1000;
    if(t>=state.duration){state.playing=false;state.time=state.duration;renderTime(state.time,true);pauseAll();post({type:'film-runtime:ended',time:state.time,seekId:state.seekId});return;}
    renderTime(t,false);state.raf=requestAnimationFrame(frame);
  }
  function play(){
    if(!state.data)return;
    if(state.time>=state.duration)state.time=0;
    state.playing=true;state.originTime=state.time;state.originClock=performance.now();
    renderTime(state.time,true);state.raf=requestAnimationFrame(frame);
  }
  function mediaFailureDescription(element){
    var error=element&&element.error,code=error?finite(error.code,0):0;
    var errorNames={1:'MEDIA_ERR_ABORTED',2:'MEDIA_ERR_NETWORK',3:'MEDIA_ERR_DECODE',4:'MEDIA_ERR_SRC_NOT_SUPPORTED'};
    var source=String(element&& (element.currentSrc||element.src)||element&&element.tagName||'media').slice(0,300);
    var message=error&&typeof error.message==='string'&&error.message?': '+String(error.message).slice(0,240):'';
    return source+' [mediaError='+(errorNames[code]||code||'none')+message
      +', networkState='+finite(element&&element.networkState,-1)
      +', readyState='+finite(element&&element.readyState,-1)+']';
  }
  function eventAlreadySatisfied(element,eventName){
    if(eventName==='loadedmetadata')return finite(element&&element.readyState,0)>=1;
    if(eventName==='loadeddata')return finite(element&&element.readyState,0)>=2;
    // Image load may finish between the caller's complete check and listener registration.
    if(eventName==='load'&&element&&element.tagName==='IMG')return element.complete===true&&element.naturalWidth>0;
    // 'seeked' is deliberately not inferred from !seeking: the listener is
    // registered before assigning currentTime, so that state is not a completion signal.
    return false;
  }
  function waitForEvent(element,eventName,timeoutMs){
    return new Promise(function(resolve,reject){
      var done=false,timer=0;
      var readinessSignals=['loadedmetadata','loadeddata','canplay','progress','durationchange'];
      function cleanup(){
        if(timer)clearTimeout(timer);
        element.removeEventListener(eventName,finish);
        element.removeEventListener('error',onMediaError);
        readinessSignals.forEach(function(name){element.removeEventListener(name,onReadinessSignal);});
      }
      function finish(){
        if(done)return;done=true;cleanup();resolve();
      }
      function fail(message){
        if(done)return;done=true;cleanup();reject(new Error(message+mediaFailureDescription(element)));
      }
      function onMediaError(){
        fail('媒体元素触发 error，无法等待事件 '+eventName+'：');
      }
      function onReadinessSignal(){
        if(eventAlreadySatisfied(element,eventName))finish();
      }
      function timeout(){
        // Browser media pipelines may reach HAVE_CURRENT_DATA / HAVE_ENOUGH_DATA
        // without delivering the event to a listener attached during a source
        // transition. Readiness is the contract; the event is only the signal.
        if(eventAlreadySatisfied(element,eventName)){
          finish();
          return;
        }
        fail('等待媒体事件 '+eventName+' 超时：');
      }
      if(element.error){
        fail('媒体元素在等待事件 '+eventName+' 前已失败：');
        return;
      }
      element.addEventListener(eventName,finish,{once:true});
      element.addEventListener('error',onMediaError,{once:true});
      // Recheck readiness whenever the media pipeline reports progress. Some
      // Chromium builds can advance readyState without delivering loadeddata
      // to a listener that attaches during a source transition.
      readinessSignals.forEach(function(name){element.addEventListener(name,onReadinessSignal);});
      // Close the classic readyState/event-listener race: the event can fire
      // after the caller's state check but before this listener is attached.
      if(eventAlreadySatisfied(element,eventName)){
        finish();
        return;
      }
      timer=setTimeout(timeout,timeoutMs||8000);
    });
  }
  function startInitialVideoFrameWait(entry){
    var el=entry&&entry.el;
    if(!entry||entry.clip.tag!=='video'||!el||typeof el.requestVideoFrameCallback!=='function')return;
    entry.initialFramePromise=new Promise(function(resolve){
      entry.initialFrameResolve=resolve;
      try{
        entry.initialFrameCallbackId=el.requestVideoFrameCallback(function(_now,metadata){
          entry.initialFrameCallbackId=null;
          entry.lastPresentedFrames=metadata?finite(metadata.presentedFrames,NaN):NaN;
          entry.lastPresentedMediaTime=metadata?finite(metadata.mediaTime,NaN):NaN;
          entry.initialFrameResolve=null;
          resolve(metadata||null);
        });
      }catch(error){
        entry.initialFrameError=String(error&&error.message||error);
        entry.initialFrameCallbackId=null;
        entry.initialFrameResolve=null;
        resolve(null);
      }
    });
  }
  function cancelInitialVideoFrameWait(entry){
    if(!entry)return;
    if(entry.initialFrameCallbackId!=null&&entry.el&&typeof entry.el.cancelVideoFrameCallback==='function'){
      try{entry.el.cancelVideoFrameCallback(entry.initialFrameCallbackId);}catch(_){}
    }
    entry.initialFrameCallbackId=null;
    if(typeof entry.initialFrameResolve==='function'){
      var resolve=entry.initialFrameResolve;
      entry.initialFrameResolve=null;
      resolve(null);
    }
  }
  async function awaitInitialVideoFrame(entry,desired){
    if(!entry||!entry.initialFramePromise)return null;
    var timer=0;
    var metadata=await new Promise(function(resolve,reject){
      var done=false;
      timer=setTimeout(function(){
        if(done)return;done=true;
        reject(new Error('视频片段 '+entry.clip.id+' 初始帧等待超过 12 秒；拒绝使用未确认的画面'));
      },12000);
      entry.initialFramePromise.then(function(value){
        if(done)return;done=true;clearTimeout(timer);
        if(!value)reject(new Error('视频片段 '+entry.clip.id+' 无法确认初始呈现帧：'+String(entry.initialFrameError||'requestVideoFrameCallback 未返回帧元数据')));
        else resolve(value);
      },function(error){
        if(done)return;done=true;clearTimeout(timer);reject(error);
      });
    });
    var mediaTime=metadata?Number(metadata.mediaTime):NaN;
    var sourceFps=finite(entry.clip.source_fps,finite(state.fps,30));
    var tolerance=0.5/Math.max(1,sourceFps)+0.002;
    if(!Number.isFinite(mediaTime)||Math.abs(mediaTime-desired)>tolerance){
      throw new Error('视频片段 '+entry.clip.id+' 的初始呈现时间 '+(Number.isFinite(mediaTime)?mediaTime.toFixed(6):'未知')+'s 与请求时间 '+desired.toFixed(6)+'s 不匹配');
    }
    return metadata;
  }
  function mediaFrameRangeSnapshot(ranges){
    var output=[];
    try{
      var count=Math.min(8,Math.max(0,Number(ranges&&ranges.length)||0));
      for(var i=0;i<count;i++){
        var start=Number(ranges.start(i)),end=Number(ranges.end(i));
        output.push({start:Number.isFinite(start)?start:null,end:Number.isFinite(end)?end:null});
      }
    }catch(_){}
    return output;
  }
  function mediaFrameTimeoutTelemetry(el,clip,desired,sourceFps,timeTolerance,previousPresentedFrames,
      previousPresentedMediaTime,frameNumber,timelineTime,startedAt,callbackCount,callbackPending,callbackTrace,eventTrace,markers){
    function numberOrNull(value){
      var number=Number(value);
      return Number.isFinite(number)?number:null;
    }
    var mediaError=null,quality=null;
    try{
      var error=el&&el.error;
      if(error)mediaError={code:numberOrNull(error.code),message:String(error.message||'').slice(0,180)};
    }catch(_){}
    try{
      if(el&&typeof el.getVideoPlaybackQuality==='function'){
        var q=el.getVideoPlaybackQuality();
        if(q)quality={
          totalVideoFrames:numberOrNull(q.totalVideoFrames),
          droppedVideoFrames:numberOrNull(q.droppedVideoFrames),
          corruptedVideoFrames:numberOrNull(q.corruptedVideoFrames)
        };
      }
    }catch(_){}
    var elapsed=0;
    try{elapsed=Math.max(0,performance.now()-startedAt);}catch(_){}
    return {
      kind:'MEDIA_FRAME_TIMEOUT_TELEMETRY',
      clip:{
        id:String(clip&&clip.id||'').slice(0,120),
        tag:String(clip&&clip.tag||'').slice(0,20),
        at:numberOrNull(clip&&clip.at),
        end:numberOrNull(clip&&clip.end),
        sourceFps:numberOrNull(sourceFps),
        source:String(el&&(el.currentSrc||el.src)||'').slice(0,320)
      },
      request:{
        frameNumber:numberOrNull(frameNumber),
        timelineTime:numberOrNull(timelineTime),
        desiredMediaTime:numberOrNull(desired),
        timeTolerance:numberOrNull(timeTolerance),
        baselinePresentedFrames:numberOrNull(previousPresentedFrames),
        baselineMediaTime:numberOrNull(previousPresentedMediaTime)
      },
      video:{
        currentTime:numberOrNull(el&&el.currentTime),
        duration:numberOrNull(el&&el.duration),
        seeking:!!(el&&el.seeking),
        paused:!!(el&&el.paused),
        ended:!!(el&&el.ended),
        readyState:numberOrNull(el&&el.readyState),
        networkState:numberOrNull(el&&el.networkState),
        videoWidth:numberOrNull(el&&el.videoWidth),
        videoHeight:numberOrNull(el&&el.videoHeight),
        playbackRate:numberOrNull(el&&el.playbackRate),
        muted:!!(el&&el.muted),
        mediaError:mediaError
      },
      ranges:{
        buffered:mediaFrameRangeSnapshot(el&&el.buffered),
        seekable:mediaFrameRangeSnapshot(el&&el.seekable),
        played:mediaFrameRangeSnapshot(el&&el.played)
      },
      playbackQuality:quality,
      page:{
        visibilityState:String(document.visibilityState||'unknown'),
        userAgent:String(navigator&&navigator.userAgent||'').slice(0,180)
      },
      wait:{
        elapsedMs:numberOrNull(elapsed),
        callbackCount:callbackCount,
        callbackPending:!!callbackPending,
        callbacks:callbackTrace.slice(-12),
        events:eventTrace.slice(-24),
        markers:markers.slice(-12)
      }
    };
  }
  function waitForPresentedVideoFrame(el,entry,clip,desired,previousPresentedFrames,previousPresentedMediaTime,frameNumber,timelineTime){
    var resolvePromise,rejectPromise,done=false,timer=0,callbackId=null;
    var sourceFps=finite(clip.source_fps,finite(state.fps,30));
    var timeTolerance=0.5/Math.max(1,sourceFps)+0.002;
    var startedAt=performance.now(),callbackCount=0,callbackTrace=[],eventTrace=[],markers=[];
    var watchedEvents=['seeking','seeked','timeupdate','loadedmetadata','loadeddata','canplay',
      'play','playing','pause','ended','ratechange','waiting','stalled','suspend','progress','error','abort','emptied'];
    if(!Number.isFinite(previousPresentedFrames)){
      throw new Error('视频片段 '+clip.id+' 无法建立先前的呈现帧计数基线；拒绝确认可能过期的帧');
    }
    var promise=new Promise(function(resolve,reject){resolvePromise=resolve;rejectPromise=reject;});
    var originalPlaybackRate=Number(el&&el.playbackRate);
    if(!Number.isFinite(originalPlaybackRate)||originalPlaybackRate<=0)originalPlaybackRate=1;
    var waitPlaybackRate=Math.min(originalPlaybackRate,1);
    var playbackRateAdjusted=false;
    function restorePlaybackRate(){
      if(!playbackRateAdjusted)return;
      playbackRateAdjusted=false;
      try{el.playbackRate=originalPlaybackRate;}catch(_){}
    }
    function usePrecisePlaybackRate(){
      if(done||waitPlaybackRate===originalPlaybackRate)return;
      try{
        el.playbackRate=waitPlaybackRate;
        playbackRateAdjusted=true;
      }catch(_){}
    }
    function elapsed(){
      return Math.max(0,performance.now()-startedAt);
    }
    function recordMarker(name){
      markers.push({
        name:String(name).slice(0,60),
        atMs:elapsed(),
        currentTime:Number.isFinite(Number(el.currentTime))?Number(el.currentTime):null,
        seeking:!!el.seeking,
        readyState:finite(el.readyState,-1),
        networkState:finite(el.networkState,-1)
      });
      if(markers.length>24)markers.shift();
    }
    function onMediaEvent(event){
      eventTrace.push({
        type:String(event&&event.type||'unknown').slice(0,32),
        atMs:elapsed(),
        currentTime:Number.isFinite(Number(el.currentTime))?Number(el.currentTime):null,
        seeking:!!el.seeking,
        readyState:finite(el.readyState,-1),
        networkState:finite(el.networkState,-1),
        mediaErrorCode:el.error?finite(el.error.code,0):0
      });
      if(eventTrace.length>48)eventTrace.shift();
    }
    watchedEvents.forEach(function(name){try{el.addEventListener(name,onMediaEvent);}catch(_){}});
    function cleanup(){
      if(timer)clearTimeout(timer);
      if(callbackId!=null&&typeof el.cancelVideoFrameCallback==='function'){
        try{el.cancelVideoFrameCallback(callbackId);}catch(_){}
      }
      callbackId=null;
      watchedEvents.forEach(function(name){try{el.removeEventListener(name,onMediaEvent);}catch(_){}});
    }
    function finish(error,metadata){
      if(done)return;
      done=true;cleanup();
      if(error||!metadata)restorePlaybackRate();
      // Keep a successfully presented frame alive until prepareFrameEntry copies it
      // into the offline capture canvas. Pausing inside RVFC can drop HAVE_CURRENT_DATA
      // on Chromium near the end of a short clip. Failed waits still stop playback.
      if(error){try{el.pause();}catch(_){}}
      if(error)rejectPromise(error);else resolvePromise(metadata||null);
    }
    function requestNext(){
      if(done)return;
      try{callbackId=el.requestVideoFrameCallback(onFrame);}
      catch(error){finish(new Error('无法等待视频呈现帧：'+clip.id+' '+String(error&&error.message||error)));}
    }
    function onFrame(now,metadata){
      callbackId=null;
      if(done)return;
      callbackCount+=1;
      callbackTrace.push({
        atMs:elapsed(),
        callbackNow:numberOrNull(now),
        expectedDisplayTime:numberOrNull(metadata&&metadata.expectedDisplayTime),
        mediaTime:numberOrNull(metadata&&metadata.mediaTime),
        presentedFrames:numberOrNull(metadata&&metadata.presentedFrames),
        width:numberOrNull(metadata&&metadata.width),
        height:numberOrNull(metadata&&metadata.height),
        processingDuration:numberOrNull(metadata&&metadata.processingDuration)
      });
      if(callbackTrace.length>32)callbackTrace.shift();
      var mediaTime=metadata?Number(metadata.mediaTime):NaN;
      var presentedFrames=metadata?Number(metadata.presentedFrames):NaN;
      var frameAdvanced=Number.isFinite(presentedFrames)&&presentedFrames>previousPresentedFrames;
      var timeMatches=Number.isFinite(mediaTime)&&Math.abs(mediaTime-desired)<=timeTolerance;
      if(frameAdvanced&&timeMatches){
        // requestVideoFrameCallback is the point at which Chromium has just
        // presented this exact source frame. Copy it synchronously in the same
        // callback stack; resolving the promise first leaves a microtask gap in
        // which Chromium may drop HAVE_CURRENT_DATA near the end of a clip.
        try{
          if(!entry||!entry.active||el.style.display==='none'){
            throw new Error('Clip '+clip.id+' was no longer active when its confirmed frame was captured');
          }
          syncRenderCaptureCanvas(entry,frameNumber,metadata);
          if(entry.renderCaptureFrameNumber!==frameNumber){
            throw new Error('Clip '+clip.id+' was no longer active when its confirmed frame was captured');
          }
        }catch(error){
          finish(new Error('Clip '+clip.id+' failed to freeze its confirmed frame inside the RVFC callback: '+String(error&&error.message||error)));
          return;
        }
        finish(null,{mediaTime:mediaTime,presentedFrames:presentedFrames});
        return;
      }
      requestNext();
    }
    function numberOrNull(value){
      var number=Number(value);
      return Number.isFinite(number)?number:null;
    }
    recordMarker('frame-wait-registered');
    timer=setTimeout(function(){
      var telemetry;
      try{
        telemetry=JSON.stringify(mediaFrameTimeoutTelemetry(
          el,clip,desired,sourceFps,timeTolerance,previousPresentedFrames,previousPresentedMediaTime,
          frameNumber,timelineTime,startedAt,callbackCount,callbackId!=null,callbackTrace,eventTrace,markers
        ));
      }catch(error){
        telemetry=JSON.stringify({kind:'MEDIA_FRAME_TIMEOUT_TELEMETRY',captureError:String(error&&error.message||error).slice(0,180)});
      }
      finish(new Error('视频片段 '+clip.id+' 在源时间 '+desired.toFixed(6)+'s 等待新的呈现帧超时；拒绝导出可能过期的画面；MEDIA_FRAME_TIMEOUT_TELEMETRY='+telemetry));
    },12000);
    usePrecisePlaybackRate();
    requestNext();
    return {
      promise:promise,
      mark:function(name){recordMarker(name);},
      restorePlaybackRate:restorePlaybackRate,
      startPlayback:function(){
        // A paused seek can submit an earlier frame, then stop producing compositor frames.
        // Advance only until the existing exact RVFC predicate confirms the requested PTS.
        if(done)return;
        recordMarker('frame-play-requested');
        try{
          var playback=el.play();
          if(playback&&typeof playback.then==='function'){
            playback.then(function(){recordMarker('frame-play-started');},function(error){
              finish(new Error('无法推进视频呈现帧：'+clip.id+' '+String(error&&error.message||error)));
            });
          }else recordMarker('frame-play-started');
        }catch(error){
          finish(new Error('无法推进视频呈现帧：'+clip.id+' '+String(error&&error.message||error)));
        }
      },
      cancel:function(){
        // Resolve rather than leave an unobserved rejection when assigning currentTime itself fails.
        finish(null,null);
      }
    };
  }
  function nextFrame(){return new Promise(function(resolve){requestAnimationFrame(function(){resolve();});});}
  async function prepareFrameEntry(entry,t,frameNumber){
    var clip=entry.clip,el=entry.el,tag=clip.tag;
    if(entry.gradeError)throw entry.gradeError;
    if(entry.gradeLutPromise)await entry.gradeLutPromise;
    if(entry.gradeError)throw entry.gradeError;
    var at=finite(clip.at,0),end=clip.end;
    // Offline export uses half-open clip intervals [at, end); the incoming clip owns the cut timestamp.
    if(!(at<=t&&(end==null||t<end)))return;
    if(tag==='video'||tag==='audio'){
      el.muted=true;
      try{el.pause();}catch(_){}
      if(el.readyState===0)await waitForEvent(el,'loadedmetadata',12000);
      if(el.readyState===0)throw new Error('素材元数据加载失败：'+clip.id);
      if(tag==='video'&&el.readyState<2)await waitForEvent(el,'loadeddata',12000);
      if(tag==='video'&&el.readyState<2)throw new Error('视频尚未解码出可呈现画面：'+clip.id);
      var desired=mediaTime(clip,t);
      if(Number.isFinite(el.duration)&&el.duration>0)desired=Math.min(desired,Math.max(0,el.duration-0.001));
      var sourceFps=finite(clip.source_fps,finite(state.fps,30));
      var seekThreshold=Math.max(0.001,0.5/Math.max(1,sourceFps));
      var needsSeek=Math.abs(finite(el.currentTime,0)-desired)>seekThreshold;
      var frameWait=null;
      if(tag==='video'&&needsSeek){
        if(typeof el.requestVideoFrameCallback!=='function'){
          throw new Error('当前浏览器不支持 requestVideoFrameCallback；无法确认视频帧已准确呈现：'+clip.id);
        }
        // Establish an actual presented-frame counter before any seek. If the first
        // frame is still pending, a near-zero seek must not accept it as the target.
        if(!Number.isFinite(entry.lastPresentedFrames)){
          var baselineTime=finite(el.currentTime,0);
          var baseline=await awaitInitialVideoFrame(entry,baselineTime);
          if(!baseline||!Number.isFinite(Number(baseline.presentedFrames))||!Number.isFinite(Number(baseline.mediaTime))){
            throw new Error('视频片段 '+clip.id+' 缺少有效初始呈现帧计数，拒绝执行无法验证的 seek');
          }
          entry.lastPresentedFrames=Number(baseline.presentedFrames);
          entry.lastPresentedMediaTime=Number(baseline.mediaTime);
        }
        // Cancel the first-frame callback before the seek so it cannot consume the
        // seek's new presentation event out of order.
        cancelInitialVideoFrameWait(entry);
        // Register before changing currentTime; after seeked, the requested frame
        // may already have reached the compositor and a late callback can hang.
        frameWait=waitForPresentedVideoFrame(el,entry,clip,desired,entry.lastPresentedFrames,entry.lastPresentedMediaTime,frameNumber,t);
      }
      if(tag==='video'&&!needsSeek&&!Number.isFinite(entry.lastPresentedMediaTime)){
        var initialPresented=await awaitInitialVideoFrame(entry,desired);
        if(!initialPresented)throw new Error('视频片段 '+clip.id+' 未确认初始呈现帧');
        if(Number.isFinite(initialPresented.presentedFrames))entry.lastPresentedFrames=initialPresented.presentedFrames;
        entry.lastPresentedMediaTime=initialPresented.mediaTime;
      }
      if(tag==='video'&&!needsSeek){
        var confirmedMediaTime=Number(entry.lastPresentedMediaTime);
        var confirmedTolerance=0.5/Math.max(1,sourceFps)+0.002;
        if(!Number.isFinite(confirmedMediaTime)||Math.abs(confirmedMediaTime-desired)>confirmedTolerance){
          throw new Error('视频片段 '+clip.id+' 最近确认的呈现时间与请求时间不匹配：'
            +(Number.isFinite(confirmedMediaTime)?confirmedMediaTime.toFixed(6):'未知')
            +'s → '+desired.toFixed(6)+'s');
        }
      }
      if(needsSeek){
        var seeked=waitForEvent(el,'seeked',12000);
        try{
          if(frameWait)frameWait.mark('seek-assignment-start');
          el.currentTime=desired;
          if(frameWait)frameWait.mark('seek-assignment-returned');
        }
        catch(error){
          if(frameWait)frameWait.cancel();
          throw new Error('无法定位素材时间：'+clip.id+' '+error.message);
        }
        try{
          await seeked;
          if(frameWait)frameWait.mark('seeked-resolved');
        }
        catch(error){
          if(frameWait)frameWait.cancel();
          throw error;
        }
      }
      if(frameWait){
        frameWait.startPlayback();
        var presented=await frameWait.promise;
        if(!presented)throw new Error('视频片段 '+clip.id+' 未确认所需时间的呈现帧');
        if(Number.isFinite(presented.presentedFrames))entry.lastPresentedFrames=presented.presentedFrames;
        entry.lastPresentedMediaTime=presented.mediaTime;
      }
      // Copy the exact RVFC-confirmed frame synchronously before pausing. Waiting
      // for sibling clips can otherwise let this video advance or discard its frame.
      try{
        syncRenderCaptureCanvas(entry,frameNumber);
      }finally{
        try{el.pause();}catch(_){}
        if(frameWait)frameWait.restorePlaybackRate();
      }
    }else if(tag==='img'){
      if(!el.complete)await waitForEvent(el,'load',12000);
      if(!el.complete||!el.naturalWidth||!el.naturalHeight){
        throw new Error('图片素材未成功解码：'+clip.id+' '+String(el.currentSrc||el.src||''));
      }
      if(typeof el.decode==='function')await el.decode();
      if(entry.grade){
        if(entry.gradeError)throw entry.gradeError;
        if(!gradeLutReady(entry))throw new Error('LUT 尚未加载：'+clip.id);
        var imageCanvas=ensureGradeCanvas(entry);
        if(imageCanvas.parentNode!==el.parentNode||imageCanvas.previousElementSibling!==el){
          el.parentNode.insertBefore(imageCanvas,el.nextSibling);
        }
        imageCanvas.width=el.naturalWidth;imageCanvas.height=el.naturalHeight;
        copyGradeStyles(el,imageCanvas);
        gradeEngine.apply(el,entry.grade,entry.gradeLut,imageCanvas,
          imageCanvas.width,imageCanvas.height,
          gradeLutKey(entry));
        el.style.setProperty('content-visibility','hidden','important');
      }
    }else if(tag==='iframe'){
      var localTime=mediaTime(clip,t);
      if(entry.iframeLoadError)throw new Error('HTML 镜头加载失败：'+clip.id);
      if(!entry.iframeLoaded){
        await new Promise(function(resolve,reject){
          var timer=setTimeout(function(){cleanup();reject(new Error('HTML 镜头加载超时：'+clip.id));},15000);
          function cleanup(){clearTimeout(timer);el.removeEventListener('load',loaded);el.removeEventListener('error',failed);}
          function loaded(){cleanup();entry.iframeLoaded=true;resolve();}
          function failed(){cleanup();entry.iframeLoadError=true;reject(new Error('HTML 镜头加载失败：'+clip.id));}
          el.addEventListener('load',loaded,{once:true});el.addEventListener('error',failed,{once:true});
          if(entry.iframeLoaded){cleanup();resolve();}
        });
      }
      var sceneSrc=String(clip.attrs&&clip.attrs.src||'').split('#',1)[0].replace(/\\/g,'/');
      if(sceneSrc.endsWith('scenes/subtitles.html')){
        // Generated subtitle pages retain their backward-compatible exact-time
        // acknowledgement; authored scenes use the explicit frame(t) contract.
        await new Promise(function(resolve,reject){
          var timer=setTimeout(function(){window.removeEventListener('message',onMessage);reject(new Error('字幕页未确认指定帧：'+clip.id));},6000);
          function onMessage(event){
            if(event.source!==el.contentWindow||!event.data||event.data.type!=='film-time:ready')return;
            if(Math.abs(Number(event.data.time)-localTime)>0.0001)return;
            clearTimeout(timer);window.removeEventListener('message',onMessage);resolve();
          }
          window.addEventListener('message',onMessage);
          el.contentWindow.postMessage({type:'film-time',time:localTime,overrides:(clip.attrs||{}).overrides||null},'*');
        });
      }else{
        await new Promise(function(resolve,reject){
          var timer=setTimeout(function(){
            window.removeEventListener('message',onMessage);
            reject(new Error('HTML 镜头 '+clip.id+' 未在规定时间内响应 window.film.frame(t)'));
          },15000);
          function onMessage(event){
            var reply=event.data;
            if(event.source!==el.contentWindow||!reply||reply.type!=='film-frame:ready')return;
            if(Number(reply.frame)!==Number(frameNumber)||Math.abs(Number(reply.time)-localTime)>0.0001)return;
            clearTimeout(timer);window.removeEventListener('message',onMessage);
            if(!reply.supported)reject(new Error(String(reply.error||('HTML 镜头 '+clip.id+' 未实现 window.film.frame(t)'))));
            else if(reply.error)reject(new Error(String(reply.error)));
            else resolve();
          }
          window.addEventListener('message',onMessage);
          try{
            if(!el.contentWindow)throw new Error('镜头 iframe 尚未创建');
            el.contentWindow.postMessage({type:'film-frame',time:localTime,frame:frameNumber,overrides:(clip.attrs||{}).overrides||null},'*');
          }catch(error){
            clearTimeout(timer);window.removeEventListener('message',onMessage);reject(error);
          }
        });
      }
    }
  }
  function isAuthoredSceneEntry(entry){
    if(!entry||!entry.clip||entry.clip.tag!=='iframe')return false;
    var source=String(entry.clip.attrs&&entry.clip.attrs.src||'').split('#',1)[0]
      .replace(/\\/g,'/').replace(/^\.\//,'');
    try{
      var mediaUrl=new URL(String(entry.clip.media_url||''),window.location.href);
      source=mediaUrl.searchParams.get('src')||source;
    }catch(_){}
    source=String(source||'').replace(/\\/g,'/').replace(/^\.\//,'');
    return source.indexOf('scenes/')===0;
  }
  function versionedSceneUrl(entry,revision){
    var raw=sourceBase(entry.clip.media_url||entry.el.getAttribute('src')||entry.el.src||'');
    var url=new URL(raw,window.location.href);
    url.searchParams.set('scene_revision',String(revision||Date.now()));
    return url.toString();
  }
  function reloadAuthoredScene(entry,revision){
    return new Promise(function(resolve){
      var el=entry.el,done=false,timer=0;
      function finish(ok){
        if(done)return;done=true;
        if(timer)clearTimeout(timer);
        el.removeEventListener('load',loaded);
        el.removeEventListener('error',failed);
        entry.iframeLoaded=!!ok;
        entry.iframeLoadError=!ok;
        resolve(!!ok);
      }
      function loaded(){finish(true);}
      function failed(){finish(false);}
      entry.iframeLoaded=false;entry.iframeLoadError=false;
      el.addEventListener('load',loaded);
      el.addEventListener('error',failed);
      timer=setTimeout(function(){finish(false);},15000);
      try{el.src=versionedSceneUrl(entry,revision);}
      catch(_){finish(false);}
    });
  }
  function refreshAuthoredScenes(message){
    var revision=String(message&&message.scene_revision||'');
    if(!state.data){
      post({type:'film-runtime:scenes-refreshed',project_id:'',scene_revision:revision,count:0,failed:0});
      return;
    }
    var targets=[];
    state.tracks.forEach(function(track){
      track.clips.forEach(function(entry){
        if(isAuthoredSceneEntry(entry))targets.push(entry);
      });
    });
    Promise.all(targets.map(function(entry){return reloadAuthoredScene(entry,revision);})).then(function(results){
      if(state.data)renderTime(state.time,true);
      post({
        type:'film-runtime:scenes-refreshed',
        project_id:String(state.data&&state.data.project_id||''),
        scene_revision:revision,
        count:targets.length,
        failed:results.filter(function(ok){return !ok;}).length
      });
    });
  }
  function syncRenderCaptureCanvas(entry,frameNumber,presentedFrameMetadata){
    if(!entry||!entry.clip||entry.clip.tag!=='video'||!entry.el)return;
    var video=entry.el,canvas=entry.renderCaptureCanvas;
    if(!entry.active||video.style.display==='none'){
      if(canvas)canvas.style.display='none';
      return;
    }
    if(canvas&&Number.isFinite(frameNumber)&&entry.renderCaptureFrameNumber===frameNumber){
      canvas.style.display='block';
      return;
    }
    // An RVFC-confirmed callback proves a frame was submitted to the compositor.
    // Chromium can report HAVE_METADATA at the end of a short clip while that
    // just-presented frame remains drawable. For that callback, try drawImage
    // directly and use RVFC dimensions as fallback; ordinary callers still require
    // HAVE_CURRENT_DATA. drawImage is the final fail-closed validity check.
    var frameWidth=Number(video.videoWidth),frameHeight=Number(video.videoHeight);
    if(presentedFrameMetadata){
      if(!Number.isFinite(frameWidth)||frameWidth<1)frameWidth=Number(presentedFrameMetadata.width);
      if(!Number.isFinite(frameHeight)||frameHeight<1)frameHeight=Number(presentedFrameMetadata.height);
    }
    if((!presentedFrameMetadata&&video.readyState<2)||!Number.isFinite(frameWidth)||frameWidth<1
        ||!Number.isFinite(frameHeight)||frameHeight<1){
      // Diagnostic-only evidence for a failed, confirmed-frame capture. Keep
      // media paths and source URLs out of the log; emit bounded valid JSON.
      try{
        var MAX_TELEMETRY_JSON_CHARS=2000;
        var mediaError=video.error||null;
        var captureTelemetry={
          clipId:String(entry.clip&&entry.clip.id||'unknown').slice(0,200),
          readyState:video.readyState,
          videoWidth:video.videoWidth,
          videoHeight:video.videoHeight,
          currentTime:video.currentTime,
          duration:video.duration,
          ended:video.ended,
          paused:video.paused,
          seeking:video.seeking,
          networkState:video.networkState,
          mediaError:mediaError?{code:mediaError.code,message:String(mediaError.message||'').slice(0,256)}:null,
          lastPresentedFrames:entry.lastPresentedFrames,
          lastPresentedMediaTime:entry.lastPresentedMediaTime,
          frame:state.currentRenderFrame,
          time:state.time,
          performanceNowMs:performance.now()
        };
        var serializedTelemetry=JSON.stringify(captureTelemetry);
        if(serializedTelemetry.length>MAX_TELEMETRY_JSON_CHARS){
          serializedTelemetry=JSON.stringify({
            clipId:String(entry.clip&&entry.clip.id||'unknown').slice(0,200),
            frame:state.currentRenderFrame,
            time:state.time,
            telemetryTruncated:true
          });
        }
        console.log('MEDIA_FRAME_CAPTURE_TELEMETRY='+serializedTelemetry);
      }catch(_){}
      throw new Error('Video clip '+String(entry.clip.id||'(unknown)')+' has no drawable dimensions after frame confirmation');
    }
    if(!canvas){
      canvas=document.createElement('canvas');
      canvas.className=video.className;
      canvas.removeAttribute('id');
      canvas.setAttribute('aria-hidden','true');
      canvas.setAttribute('data-render-capture-for',String(entry.clip.id||''));
      entry.renderCaptureCanvas=canvas;
    }
    if(canvas.width!==frameWidth)canvas.width=frameWidth;
    if(canvas.height!==frameHeight)canvas.height=frameHeight;
    var context=canvas.getContext('2d');
    if(entry.grade){
      if(entry.gradeError)throw entry.gradeError;
      if(!gradeLutReady(entry)){
        throw new Error('LUT 尚未加载：'+String(entry.clip.id||'(unknown)'));
      }
      copyGradeStyles(video,canvas);
      gradeEngine.apply(video,entry.grade,entry.gradeLut,canvas,canvas.width,canvas.height,
        gradeLutKey(entry));
    }else{
      if(!context)throw new Error('视频片段 '+String(entry.clip.id||'(unknown)')+' 无法创建离线帧捕获 canvas');
      context.clearRect(0,0,canvas.width,canvas.height);
      try{context.drawImage(video,0,0,canvas.width,canvas.height);}
      catch(error){throw new Error('视频片段 '+String(entry.clip.id||'(unknown)')+' 无法将已确认的视频帧绘制到离线 canvas：'+String(error&&error.message||error));}
    }

    // Chromium may expose the decoded frame to drawImage(video) while its
    // composited video layer is still black in page screenshots. During offline
    // frame capture only, paint the same confirmed frame as a DOM canvas sibling.
    // The video element remains attached and continues to own decode/seek state.
    var computed=window.getComputedStyle(video);
    var visualProperties=[
      'position','left','top','right','bottom','width','height','box-sizing',
      'margin-top','margin-right','margin-bottom','margin-left',
      'padding-top','padding-right','padding-bottom','padding-left',
      'border-top-width','border-right-width','border-bottom-width','border-left-width',
      'border-top-style','border-right-style','border-bottom-style','border-left-style',
      'border-top-color','border-right-color','border-bottom-color','border-left-color',
      'border-top-left-radius','border-top-right-radius','border-bottom-right-radius','border-bottom-left-radius',
      'object-fit','object-position','opacity','transform','transform-origin','transform-box',
      'rotate','translate','scale','filter','clip-path','clip-rule','z-index',
      'visibility','mix-blend-mode','isolation','will-change','contain',
      'overflow-x','overflow-y','box-shadow',
      'outline-width','outline-style','outline-color','outline-offset',
      'mask-image','mask-clip','mask-mode','mask-origin','mask-position','mask-repeat','mask-size','mask-composite',
      'backdrop-filter','perspective','perspective-origin','transform-style','backface-visibility'
    ];
    canvas.style.cssText='';
    visualProperties.forEach(function(name){
      var value=computed.getPropertyValue(name);
      if(value)canvas.style.setProperty(name,value);
    });
    canvas.style.setProperty('display','block','important');
    canvas.style.setProperty('pointer-events','none','important');
    canvas.style.setProperty('overflow','hidden');
    if(video.parentNode&&(
      canvas.parentNode!==video.parentNode||canvas.previousElementSibling!==video
    )){
      video.parentNode.insertBefore(canvas,video.nextSibling);
    }
    if(Number.isFinite(frameNumber))entry.renderCaptureFrameNumber=frameNumber;
  }
  async function renderFrame(message){
    state.renderMode=true;state.playing=false;
    if(state.raf)cancelAnimationFrame(state.raf);state.raf=0;
    state.time=clamp(finite(message.time,0),0,state.duration);
    state.currentRenderFrame=finite(message.frame,NaN);
    renderTime(state.time,true);
    try{
      var jobs=[];
      state.tracks.forEach(function(track){
        track.clips.forEach(function(entry){
          // Keep the stable FilmDocument identity attached to asynchronous media/scene
          // failures. Promise.all otherwise exposes only an opaque iframe stack and
          // leaves users guessing which timeline clip blocked the export.
          var clip=entry&&entry.clip?entry.clip:{};
          var clipId=String(clip.id||'(unknown)');
          var clipTag=String(clip.tag||'unknown');
          jobs.push(prepareFrameEntry(entry,state.time,message.frame).catch(function(error){
            var rawDetail=String(error&&error.message||error||'未知渲染错误');
            var detailLimit=rawDetail.indexOf('MEDIA_FRAME_TIMEOUT_TELEMETRY=')>=0?16*1024:1800;
            var detail=rawDetail.slice(0,detailLimit);
            if(detail.indexOf(clipId)>=0)return Promise.reject(new Error(detail));
            return Promise.reject(new Error('片段 '+clipId+' ('+clipTag+') 渲染失败：'+detail));
          }));
        });
      });
      await Promise.all(jobs);
      state.tracks.forEach(function(track){
        track.clips.forEach(function(entry){
          if(entry&&entry.clip&&entry.clip.tag==='video')syncRenderCaptureCanvas(entry,message.frame);
        });
      });
      await nextFrame();await nextFrame();
      post({type:'film-runtime:frame-ready',frame:message.frame,time:state.time,rev:state.rev});
    }catch(error){
      post({type:'film-runtime:frame-ready',frame:message.frame,time:state.time,rev:state.rev,error:String(error&&error.message||error)});
    }
  }
  function pause(){
    state.playing=false;if(state.raf)cancelAnimationFrame(state.raf);state.raf=0;
    renderTime(state.time,true);pauseAll();post({type:'film-runtime:paused',time:state.time,seekId:state.seekId});
  }
  window.addEventListener('resize',fitStage);
  function findEntryForFrame(source){
    for(var i=0;i<state.tracks.length;i++){
      for(var j=0;j<state.tracks[i].clips.length;j++){
        var entry=state.tracks[i].clips[j];
        if(entry.clip.tag==='iframe'&&entry.el.contentWindow===source)return entry;
      }
    }
    return null;
  }
  function forwardSceneElementEvent(event,message){
    var mappedType={
      'film-element-selected':'film-runtime:element-selected',
      'film-element-hover':'film-runtime:element-hover',
      'film-element-preview':'film-runtime:element-preview',
      'film-element-drag-end':'film-runtime:element-drag-end',
      'film-inspect-ready':'film-runtime:inspect-ready',
      'film-override-warning':'film-runtime:override-warning'
    };
    if(!message||!mappedType[message.type])return false;
    var entry=findEntryForFrame(event.source);
    if(!entry)return false;
    var rect=message.rect||{},viewportSize=message.viewport||{};
    var localWidth=Math.max(1,finite(viewportSize.width,entry.el.clientWidth));
    var localHeight=Math.max(1,finite(viewportSize.height,entry.el.clientHeight));
    var scaleX=entry.el.clientWidth/localWidth,scaleY=entry.el.clientHeight/localHeight;
    var left=entry.el.offsetLeft,top=entry.el.offsetTop;
    post({
      type:mappedType[message.type],
      rev:state.rev,clipId:entry.clip.id,selector:message.selector,tag:message.tag,text:message.text,
      textEditable:message.textEditable!==false,styles:message.styles||{},
      rect:{
        x:left+finite(rect.x,0)*scaleX,y:top+finite(rect.y,0)*scaleY,
        width:finite(rect.width,0)*scaleX,height:finite(rect.height,0)*scaleY
      },
      // Keep preview-space rect for the selection overlay, but preserve the child document's CSS design-space box for inspector round-tripping.
      localRect:message.localRect||rect,enabled:message.enabled===true,
      error:typeof message.error==='string'?message.error.slice(0,1000):'',
      warning:typeof message.warning==='string'?message.warning.slice(0,1000):''
    });
    return true;
  }
  function sendInspectMode(enabled){
    state.tracks.forEach(function(track){
      track.clips.forEach(function(entry){
        if(entry.clip.tag!=='iframe')return;
        // HTML scenes must be hit-testable in Inspect mode or browser pointer
        // events never reach the injected child-page selection bridge.
        entry.el.style.pointerEvents=enabled?'auto':'none';
        entry.el.style.cursor=enabled?'crosshair':'';
        if(entry.el.contentWindow){
          try{entry.el.contentWindow.postMessage({type:'film-inspect',enabled:!!enabled},'*');}catch(_){}
        }
      });
    });
  }
  window.addEventListener('message',function(event){
    if(event.source!==parent){
      forwardSceneElementEvent(event,event.data||{});
      return;
    }
    if(event.origin!==window.location.origin)return;
    var message=event.data||{};
    if(message.type==='film-runtime:load'){loadDocument(message.data,message.rev);post({type:'film-runtime:ready',rev:state.rev});}
    else if(message.type==='film-runtime:refresh-scenes')refreshAuthoredScenes(message);
    else if(message.type==='film-runtime:seek'){
      var requestedSeekId=Number(message.seekId);
      if(Number.isSafeInteger(requestedSeekId)&&requestedSeekId<state.seekId)return;
      if(Number.isSafeInteger(requestedSeekId))state.seekId=requestedSeekId;
      if(Number.isFinite(Number(message.time))){
        state.time=clamp(Number(message.time),0,state.duration);
        if(state.playing){state.originTime=state.time;state.originClock=performance.now();}
        renderTime(state.time,true);
      }
    }
    else if(message.type==='film-runtime:seek-pause'){
      var requestedSeekId=Number(message.seekId);
      if(Number.isSafeInteger(requestedSeekId)&&requestedSeekId<state.seekId)return;
      if(Number.isSafeInteger(requestedSeekId))state.seekId=requestedSeekId;
      state.playing=false;if(state.raf)cancelAnimationFrame(state.raf);state.raf=0;
      state.time=clamp(finite(message.time,0),0,state.duration);
      renderTime(state.time,true);pauseAll();post({type:'film-runtime:paused',time:state.time,seekId:state.seekId});
    }
    else if(message.type==='film-runtime:play')play();
    else if(message.type==='film-runtime:pause')pause();
    else if(message.type==='film-runtime:render-frame')renderFrame(message);
    else if(message.type==='film-runtime:inspect'){
      state.inspectMode=!!message.enabled;
      sendInspectMode(state.inspectMode);
    }
    else if(message.type==='film-runtime:view'){
      if(message.reset){
        state.zoom=1;state.panX=0;state.panY=0;
      }else{
        if(Number.isFinite(Number(message.zoom)))state.zoom=clamp(Number(message.zoom),0.5,4);
        if(Number.isFinite(Number(message.panX)))state.panX=Number(message.panX);
        if(Number.isFinite(Number(message.panY)))state.panY=Number(message.panY);
      }
      fitStage();postViewState();
    }
    else if(message.type==='film-runtime:element-edit'){
      var target=byId[message.clipId];
      if(target&&target.clip.tag==='iframe'&&target.el.contentWindow){
        try{target.el.contentWindow.postMessage({type:'film-element-edit',override:message.override},'*');}catch(_){}
      }
    }
  });
  window.filmRuntimeViewState=function(){
    return {zoom:finite(state.zoom,1),panX:finite(state.panX,0),panY:finite(state.panY,0),rev:state.rev};
  };
  post({type:'film-runtime:ready'});
})();
