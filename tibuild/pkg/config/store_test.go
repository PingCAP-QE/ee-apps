package config

import (
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestStorePoolSettingsDefaults(t *testing.T) {
	got, err := (Store{Driver: "mysql", DSN: "root@tcp(127.0.0.1:4000)/tibuild"}).PoolSettings()
	require.NoError(t, err)
	require.Equal(t, DefaultMaxOpenConns, got.MaxOpenConns)
	require.Equal(t, DefaultMaxIdleConns, got.MaxIdleConns)
	require.Equal(t, 3*time.Minute, got.ConnMaxLifetime)
	require.Equal(t, time.Minute, got.ConnMaxIdleTime)
}

func TestStorePoolSettingsOverrides(t *testing.T) {
	tests := []struct {
		name string
		cfg  Store
		want StorePoolSettings
	}{
		{
			name: "all fields",
			cfg: Store{
				MaxOpenConns:    16,
				MaxIdleConns:    4,
				ConnMaxLifetime: "2m",
				ConnMaxIdleTime: "30s",
			},
			want: StorePoolSettings{16, 4, 2 * time.Minute, 30 * time.Second},
		},
		{
			name: "idle capped at open",
			cfg:  Store{MaxOpenConns: 4, MaxIdleConns: 16},
			want: StorePoolSettings{4, 4, 3 * time.Minute, time.Minute},
		},
		{
			name: "zero and empty keep defaults",
			cfg:  Store{MaxOpenConns: 0, MaxIdleConns: -1, ConnMaxLifetime: "", ConnMaxIdleTime: "0s"},
			want: StorePoolSettings{32, 8, 3 * time.Minute, time.Minute},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := tt.cfg.PoolSettings()
			require.NoError(t, err)
			require.Equal(t, tt.want, got)
		})
	}
}

func TestStorePoolSettingsRejectsMalformedDuration(t *testing.T) {
	for _, cfg := range []Store{
		{ConnMaxLifetime: "three minutes"},
		{ConnMaxIdleTime: "1x"},
	} {
		_, err := cfg.PoolSettings()
		require.Error(t, err)
	}
}
