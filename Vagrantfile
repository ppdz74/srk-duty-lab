Vagrant.configure("2") do |config|
  config.vm.box = "rockylinux/9"

  config.vm.define "rocky1" do |m|
    m.vm.hostname = "rocky1"
    m.vm.network "private_network", ip: "192.168.56.11"
    m.vm.provider "virtualbox" do |vb|
      vb.memory = 2048
      vb.cpus = 2
    end
  end

  config.vm.define "rocky2" do |m|
    m.vm.hostname = "rocky2"
    m.vm.network "private_network", ip: "192.168.56.12"
    m.vm.provider "virtualbox" do |vb|
      vb.memory = 3072
      vb.cpus = 2
    end
  end
end
