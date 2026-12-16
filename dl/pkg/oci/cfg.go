package oci

type Config struct {
	Username string `yaml:"username,omitempty" json:"username,omitempty"`
	Password string `yaml:"password,omitempty" json:"password,omitempty"`
	// ArtifactRegistryADC uses the runtime Google identity for Docker GAR hosts.
	ArtifactRegistryADC bool `yaml:"artifact_registry_adc,omitempty" json:"artifact_registry_adc,omitempty"`
}
