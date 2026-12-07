import { describe, expect, it, vi } from 'vitest';

import { requestPersistentStorage, type PersistentStorageManager } from './opfs';

describe('requestPersistentStorage', () => {
  it('returns unavailable when storage is undefined or lacks persist', async () => {
    await expect(requestPersistentStorage(undefined)).resolves.toBe('unavailable');
    await expect(requestPersistentStorage({})).resolves.toBe('unavailable');
    await expect(
      requestPersistentStorage({ persisted: vi.fn(async () => false) }),
    ).resolves.toBe('unavailable');
  });

  it('returns already-persisted without calling persist when already persisted', async () => {
    const persisted = vi.fn(async () => true);
    const persist = vi.fn(async () => true);

    await expect(requestPersistentStorage({ persisted, persist })).resolves.toBe(
      'already-persisted',
    );
    expect(persisted).toHaveBeenCalledTimes(1);
    expect(persist).not.toHaveBeenCalled();
  });

  it('calls persist and returns granted when not persisted and user allows', async () => {
    const persisted = vi.fn(async () => false);
    const persist = vi.fn(async () => true);

    await expect(requestPersistentStorage({ persisted, persist })).resolves.toBe('granted');
    expect(persisted).toHaveBeenCalledTimes(1);
    expect(persist).toHaveBeenCalledTimes(1);
  });

  it('calls persist and returns denied when not persisted and user denies', async () => {
    const persisted = vi.fn(async () => false);
    const persist = vi.fn(async () => false);

    await expect(requestPersistentStorage({ persisted, persist })).resolves.toBe('denied');
    expect(persisted).toHaveBeenCalledTimes(1);
    expect(persist).toHaveBeenCalledTimes(1);
  });

  it('calls persist when persisted is omitted and returns granted or denied', async () => {
    const grantPersist = vi.fn(async () => true);
    await expect(requestPersistentStorage({ persist: grantPersist })).resolves.toBe('granted');
    expect(grantPersist).toHaveBeenCalledTimes(1);

    const denyPersist = vi.fn(async () => false);
    await expect(requestPersistentStorage({ persist: denyPersist })).resolves.toBe('denied');
    expect(denyPersist).toHaveBeenCalledTimes(1);
  });

  it('returns unavailable when persisted or persist rejects', async () => {
    const persistAfterError = vi.fn(async () => true);
    await expect(
      requestPersistentStorage({
        persisted: vi.fn(async () => {
          throw new Error('persisted failed');
        }),
        persist: persistAfterError,
      }),
    ).resolves.toBe('unavailable');
    expect(persistAfterError).not.toHaveBeenCalled();

    await expect(
      requestPersistentStorage({
        persisted: vi.fn(async () => false),
        persist: vi.fn(async () => {
          throw new Error('persist failed');
        }),
      }),
    ).resolves.toBe('unavailable');
  });

  it('preserves this binding when calling persisted and persist', async () => {
    let persistedBound = false;
    let persistBound = false;
    const storage: PersistentStorageManager = {
      async persisted() {
        persistedBound = this === storage;
        return false;
      },
      async persist() {
        persistBound = this === storage;
        return true;
      },
    };

    await expect(requestPersistentStorage(storage)).resolves.toBe('granted');
    expect(persistedBound).toBe(true);
    expect(persistBound).toBe(true);
  });
});
